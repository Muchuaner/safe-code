"""忠实代理后端检查：真实子进程 + MCP 桥接的工具往返、续接、流式与失败路径。

fake claude 通过真实的 desktop_tool_bridge.py 连接网关 unix socket，
验证 Desktop 工具调用跨 HTTP 请求停放与回填的完整链路。
"""
import http.client
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

REMOTE = Path(__file__).parents[1] / 'src/SafeCode.Core/Remote'

if os.name == 'nt':
    # desktop_gateway 仅在 CloudCLI 配置锁路径使用 fcntl；忠实代理测试不经过该路径。
    fcntl_stub = types.ModuleType('fcntl')
    fcntl_stub.LOCK_SH, fcntl_stub.LOCK_EX, fcntl_stub.LOCK_NB = 1, 2, 4
    fcntl_stub.flock = lambda *args: None
    sys.modules.setdefault('fcntl', fcntl_stub)
    for posix_only in ('termios', 'tty', 'pty'):
        sys.modules.setdefault(posix_only, types.ModuleType(posix_only))
    if not hasattr(os, 'O_NOFOLLOW'):
        os.O_NOFOLLOW = 0
    if not hasattr(os, 'O_NONBLOCK'):
        os.O_NONBLOCK = 0
    import socketserver
    if not hasattr(socketserver, 'ThreadingUnixStreamServer'):
        class _UnixShim(socketserver.ThreadingTCPServer):
            pass
        socketserver.ThreadingUnixStreamServer = _UnixShim

spec = importlib.util.spec_from_file_location('desktop_gateway', REMOTE / 'desktop_gateway.py')
g = importlib.util.module_from_spec(spec)
sys.modules['desktop_gateway'] = g
spec.loader.exec_module(g)
sys.path.insert(0, str(REMOTE))
import faithful_desktop as fd  # noqa: E402
sys.path.insert(0, str(Path(__file__).parents[1] / 'tools/desktop-api'))
import management as mgmt  # noqa: E402

SID = '4e5d3881-a9b9-49cf-9d74-dbc5d44ac788'

FAKE_CLAUDE = r'''
import json, os, subprocess, sys
from pathlib import Path
argv = sys.argv[1:]
here = Path(__file__).resolve().parent
if '--help' in argv:
    print('Usage: claude [options]')
    print('  --tools <tools>  --strict-mcp-config  --include-partial-messages')
    print('  --permission-prompts <mode>  --effort <level>  --system-prompt <prompt>')
    print('  --append-system-prompt <prompt>  --no-session-persistence  --resume <id>')
    print('  --mcp-config <json>  --allowedTools <tools>  --disallowedTools <tools>')
    raise SystemExit(0)
with (here / 'argv.jsonl').open('a', encoding='utf-8') as log:
    log.write(json.dumps(argv) + '\n')
def arg(name):
    return argv[argv.index(name) + 1] if name in argv else None
model = arg('--model') or 'claude-opus-5-5'
mcp = arg('--mcp-config')
bridge = None
if mcp:
    spec = json.loads(mcp)['mcpServers']['desktop']
    env = {**os.environ, **spec.get('env', {})}
    bridge = subprocess.Popen([spec['command'], *spec['args']], stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, env=env, text=True, bufsize=1)
def emit(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=False) + '\n')
    sys.stdout.flush()
def rpc(method, params, rid):
    bridge.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'method': method, 'params': params}) + '\n')
    bridge.stdin.flush()
    while True:
        line = bridge.stdout.readline()
        if not line:
            raise SystemExit('bridge closed')
        reply = json.loads(line)
        if reply.get('id') == rid:
            return reply
line = sys.stdin.readline()
user = json.loads(line) if line.strip() else {}
content = user.get('message', {}).get('content', [])
text = '\n'.join(b.get('text', '') for b in content if isinstance(b, dict) and b.get('type') == 'text')
emit({'type': 'system', 'subtype': 'init', 'session_id': 'sess_fake_0001'})
def message_start(mid):
    emit({'type': 'stream_event', 'event': {'type': 'message_start', 'message': {
        'id': mid, 'type': 'message', 'role': 'assistant', 'model': model,
        'content': [], 'stop_reason': None, 'usage': {'input_tokens': 100, 'output_tokens': 0}}}})
def text_block(index, value):
    emit({'type': 'stream_event', 'event': {'type': 'content_block_start', 'index': index,
          'content_block': {'type': 'text', 'text': ''}}})
    emit({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'index': index,
          'delta': {'type': 'text_delta', 'text': value}}})
    emit({'type': 'stream_event', 'event': {'type': 'content_block_stop', 'index': index}})
def finish(mid, stop, content, output=5):
    emit({'type': 'stream_event', 'event': {'type': 'message_delta', 'delta': {'stop_reason': stop},
          'usage': {'output_tokens': output}}})
    emit({'type': 'stream_event', 'event': {'type': 'message_stop'}})
    emit({'type': 'assistant', 'message': {'id': mid, 'content': content,
          'usage': {'input_tokens': 100, 'output_tokens': output}}})
    emit({'type': 'result', 'subtype': 'success', 'is_error': False,
          'usage': {'input_tokens': 100, 'output_tokens': output}})
if 'USE_TOOL' in text and bridge:
    rpc('initialize', {'protocolVersion': '2025-06-18'}, 1)
    bridge.stdin.write(json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) + '\n')
    bridge.stdin.flush()
    listed = rpc('tools/list', {}, 2)
    tool_name = listed['result']['tools'][0]['name']
    message_start('msg_fake_tool')
    emit({'type': 'stream_event', 'event': {'type': 'content_block_start', 'index': 0,
          'content_block': {'type': 'tool_use', 'id': 'toolu_fake_1', 'name': 'mcp__desktop__' + tool_name, 'input': {}}}})
    emit({'type': 'stream_event', 'event': {'type': 'content_block_delta', 'index': 0,
          'delta': {'type': 'input_json_delta', 'partial_json': '{"tz": "UTC"}'}}})
    emit({'type': 'stream_event', 'event': {'type': 'content_block_stop', 'index': 0}})
    emit({'type': 'stream_event', 'event': {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'},
          'usage': {'output_tokens': 5}}})
    emit({'type': 'stream_event', 'event': {'type': 'message_stop'}})
    emit({'type': 'assistant', 'message': {'id': 'msg_fake_tool', 'content': [
        {'type': 'tool_use', 'id': 'toolu_fake_1', 'name': 'mcp__desktop__' + tool_name, 'input': {'tz': 'UTC'}}],
        'usage': {'input_tokens': 100, 'output_tokens': 5}}})
    params = {'name': tool_name, 'arguments': {'tz': 'UTC'}}
    if 'NO_META' not in text:
        params['_meta'] = {'claudecode/toolUseId': 'toolu_fake_1'}
    reply = rpc('tools/call', params, 3)
    result_text = ''.join(b.get('text', '') for b in reply.get('result', {}).get('content', [])
                          if b.get('type') == 'text')
    message_start('msg_fake_final')
    text_block(0, 'TOOL_DONE:' + result_text)
    finish('msg_fake_final', 'end_turn', [{'type': 'text', 'text': 'TOOL_DONE:' + result_text}])
elif 'FAIL' in text:
    message_start('msg_fake_fail')
    emit({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True, 'usage': {}})
else:
    message_start('msg_fake_text')
    text_block(0, 'ECHO:' + text)
    finish('msg_fake_text', 'end_turn', [{'type': 'text', 'text': 'ECHO:' + text}])
if bridge:
    bridge.stdin.close()
    bridge.wait(timeout=5)
'''


def request(messages=None, **kwargs):
    return {'model': 'claude-opus-5-5', 'max_tokens': 2048,
            'messages': messages or [{'role': 'user', 'content': 'hello'}], **kwargs}


TOOLS = [{'name': 'get_time', 'description': 'Read the clock', 'input_schema': {'type': 'object', 'properties': {}}}]


class FaithfulTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.temp.cleanup)
        home = patch.object(g.Path, 'home', return_value=Path(self.temp.name))
        home.start()
        self.addCleanup(home.stop)
        root = Path(self.temp.name)
        (root / 'fake_claude.py').write_text(FAKE_CLAUDE, encoding='utf-8')
        if os.name == 'nt':
            wrapper = root / 'fake_claude.cmd'
            wrapper.write_text(f'@"{sys.executable}" "{root / "fake_claude.py"}" %*\n', encoding='utf-8')
        else:
            wrapper = root / 'fake_claude'
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{root / "fake_claude.py"}" "$@"\n',
                               encoding='utf-8')
            wrapper.chmod(0o755)
        self.wrapper = str(wrapper)
        self.manager = g.Manager(self.temp.name, {'token': 'local', 'instance': 'instance', 'cloudcli': None,
                                                  'desktop_backend': 'faithful', 'claudePath': self.wrapper})
        self.addCleanup(self.manager.close)
        self.backend = self.manager.faithful
        self.assertIsNotNone(self.backend)

    def argv_log(self):
        path = Path(self.temp.name) / 'argv.jsonl'
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()] if path.exists() else []

    def run_request(self, data, **kwargs):
        return self.manager.run(data, session_header=SID, **kwargs)

    def parked_tool_turn(self, text='USE_TOOL'):
        data = request([{'role': 'user', 'content': text}], tools=TOOLS)
        response = self.run_request(data)
        self.assertEqual(response['stop_reason'], 'tool_use')
        return data, response

    def test_text_turn_roundtrip_and_resume(self):
        response = self.run_request(request(system='You are a helpful desktop assistant.'))
        self.assertEqual(response['stop_reason'], 'end_turn')
        self.assertEqual(response['content'], [{'type': 'text', 'text': 'ECHO:hello'}])
        self.assertEqual(response['usage']['input_tokens'], 100)
        second = request([{'role': 'user', 'content': 'hello'},
                          {'role': 'assistant', 'content': response['content']},
                          {'role': 'user', 'content': 'again'}])
        reply = self.run_request(second)
        self.assertEqual(reply['content'], [{'type': 'text', 'text': 'ECHO:again'}])
        logs = self.argv_log()
        self.assertEqual(len(logs), 2)
        self.assertNotIn('--resume', logs[0])
        self.assertIn('--resume', logs[1])
        self.assertEqual(logs[1][logs[1].index('--resume') + 1], 'sess_fake_0001')
        self.assertIn('--append-system-prompt', logs[0])
        self.assertIn('--tools', logs[0])
        self.assertEqual(logs[0][logs[0].index('--tools') + 1], '')

    def test_tool_roundtrip_parks_across_requests(self):
        data, response = self.parked_tool_turn()
        tool = next(b for b in response['content'] if b['type'] == 'tool_use')
        self.assertEqual(tool['name'], 'get_time')
        self.assertEqual(tool['id'], 'toolu_fake_1')
        self.assertEqual(tool['input'], {'tz': 'UTC'})
        followup = request([*data['messages'],
                            {'role': 'assistant', 'content': response['content']},
                            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'toolu_fake_1',
                                                          'content': [{'type': 'text', 'text': '12:00'}]}]}],
                           tools=TOOLS)
        reply = self.run_request(followup)
        self.assertEqual(reply['stop_reason'], 'end_turn')
        self.assertEqual(reply['content'], [{'type': 'text', 'text': 'TOOL_DONE:12:00'}])
        self.assertEqual(self.backend.conversations, [])

    def test_tool_roundtrip_without_meta_fallback(self):
        data, response = self.parked_tool_turn('USE_TOOL NO_META')
        tool = next(b for b in response['content'] if b['type'] == 'tool_use')
        followup = request([*data['messages'],
                            {'role': 'assistant', 'content': response['content']},
                            {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': tool['id'],
                                                          'content': '13:00'}]}], tools=TOOLS)
        reply = self.run_request(followup)
        self.assertEqual(reply['content'], [{'type': 'text', 'text': 'TOOL_DONE:13:00'}])

    def test_expired_tool_session_is_conflict(self):
        self.parked_tool_turn()
        stale = request([{'role': 'user', 'content': [
            {'type': 'tool_result', 'tool_use_id': 'toolu_unknown', 'content': 'x'}]}], tools=TOOLS)
        with self.assertRaises(g.GatewayError) as caught:
            self.run_request(stale)
        self.assertEqual(caught.exception.status, 409)

    def test_busy_conversation_is_conflict(self):
        self.parked_tool_turn()
        with self.assertRaises(g.GatewayError) as caught:
            self.run_request(request([{'role': 'user', 'content': 'new task'}]))
        self.assertEqual(caught.exception.status, 409)

    def test_failed_turn_maps_to_bad_gateway(self):
        with self.assertRaises(g.GatewayError) as caught:
            self.run_request(request([{'role': 'user', 'content': 'FAIL please'}]))
        self.assertEqual(caught.exception.status, 502)
        self.assertEqual(self.backend.conversations, [])

    def test_probe_and_title_answered_locally(self):
        probe = request([{'role': 'user', 'content': '.'}], max_tokens=1)
        reply = self.run_request(probe)
        self.assertEqual(reply['content'], [{'type': 'text', 'text': 'OK'}])
        self.assertEqual(self.argv_log(), [])
        task = ('Generate a succinct title for this chat session. '
                'Session description: <description>Fix the login bug</description> '
                'Please generate a title for this session.')
        titled = self.run_request(request([{'role': 'user', 'content': task}]))
        self.assertIn('<title>', titled['content'][0]['text'])
        self.assertEqual(self.argv_log(), [])

    def test_count_tokens_estimate(self):
        data = request(system='You are a helpful assistant.', tools=TOOLS)
        count = self.backend.count_tokens(data)
        self.assertGreater(count, 0)
        cjk = self.backend.count_tokens(request([{'role': 'user', 'content': '中文测试内容'}]))
        ascii_same_length = self.backend.count_tokens(request([{'role': 'user', 'content': 'abcd'}]))
        self.assertGreater(cjk, ascii_same_length)
        self.assertEqual(self.backend.count_tokens({}), 1)

    def test_stop_desktop_turn_kills_parked_process(self):
        marker = 'b' * 32
        stream = types.SimpleNamespace(desktop_turn_id=marker, send_events=False,
                                       disconnected=lambda: False, forward=lambda event: None)
        data = request([{'role': 'user', 'content': 'USE_TOOL'}], tools=TOOLS)
        response = self.manager.run(data, session_header=SID, stream=stream)
        self.assertEqual(response['stop_reason'], 'tool_use')
        turn = self.backend.conversations[0].turn
        self.assertTrue(self.backend.stop_desktop_turn(marker))
        turn.child.wait(timeout=10)
        self.assertNotEqual(turn.child.poll(), None)
        self.assertEqual(self.backend.conversations, [])

    def test_prompt_review_applied_and_slot_not_leaked(self):
        self.manager.review_prompt = lambda text: 'REVIEWED:' + text
        reply = self.run_request(request())
        self.assertEqual(reply['content'], [{'type': 'text', 'text': 'ECHO:REVIEWED:hello'}])

        def blocked(text):
            raise RuntimeError('prompt blocked')

        self.manager.review_prompt = blocked
        with self.assertRaises(RuntimeError):
            self.run_request(request([{'role': 'user', 'content': 'second'}]))
        self.manager.review_prompt = None
        again = self.run_request(request([{'role': 'user', 'content': 'third'}]))
        self.assertEqual(again['content'], [{'type': 'text', 'text': 'ECHO:third'}])

    def test_system_prompt_append_default_and_replace_optin(self):
        self.run_request(request(system='You are a helpful desktop assistant.'))
        self.assertIn('--append-system-prompt', self.argv_log()[0])
        self.assertNotIn('--system-prompt', self.argv_log()[0])
        self.backend.config['faithfulSystemPrompt'] = 'replace'
        self.run_request(request([{'role': 'user', 'content': 'second'}], system='You are a helpful desktop assistant.'))
        self.assertIn('--system-prompt', self.argv_log()[1])

    def test_midturn_budget_abort(self):
        self.backend.requires_budget_abort = lambda: True
        with self.assertRaises(g.GatewayError) as caught:
            self.run_request(request())
        self.assertEqual(caught.exception.status, 402)

    def test_answer_translation_applied(self):
        self.manager.answer_translator = lambda: (lambda text: 'ZH:' + text)
        reply = self.run_request(request())
        self.assertEqual(reply['content'], [{'type': 'text', 'text': 'ZH:ECHO:hello'}])

    def test_http_count_tokens_models_and_stream(self):
        catalog = {'data': [{'id': 'claude-opus-5-5', 'type': 'model', 'display_name': 'Opus'}],
                   'has_more': False, 'first_id': 'claude-opus-5-5', 'last_id': 'claude-opus-5-5'}
        with patch.object(g, 'native_model_catalog', return_value=catalog):
            server = g.Server(self.manager)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(server.server_close)
            self.addCleanup(thread.join, 5)
            self.addCleanup(server.shutdown)
            port = server.server_address[1]
            headers = {'Authorization': 'Bearer local', 'Content-Type': 'application/json'}

            def post(path, payload):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
                self.addCleanup(conn.close)
                conn.request('POST', path, json.dumps(payload), headers)
                response = conn.getresponse()
                return response.status, response.read()

            status, body = post('/v1/messages/count_tokens', request())
            self.assertEqual(status, 200)
            self.assertGreater(json.loads(body)['input_tokens'], 0)
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=30)
            self.addCleanup(conn.close)
            conn.request('GET', '/v1/models', headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())['data'][0]['id'], 'claude-opus-5-5')
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=60)
            self.addCleanup(conn.close)
            conn.request('POST', '/v1/messages', json.dumps(request(stream=True)), headers)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn('text/event-stream', response.getheader('Content-Type'))
            events = []
            for raw in response:
                line = raw.decode().strip()
                if line.startswith('data: '):
                    events.append(json.loads(line[6:]))
            kinds = [event['type'] for event in events]
            self.assertIn('message_start', kinds)
            self.assertIn('content_block_delta', kinds)
            self.assertIn('message_stop', kinds)
            text = ''.join(event['delta']['text'] for event in events
                           if event['type'] == 'content_block_delta' and event['delta'].get('type') == 'text_delta')
            self.assertEqual(text, 'ECHO:hello')


class BackendSelectionTests(unittest.TestCase):
    """两种后端共存：网关默认＋每 Key 覆盖。"""

    def test_manager_backend_flag_dispatch(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            with patch.object(g.Path, 'home', return_value=Path(temp)):
                base = {'token': 'local', 'instance': 'instance', 'cloudcli': None}
                faithful = g.Manager(temp, {**base, 'desktop_backend': 'faithful'})
                self.addCleanup(faithful.close)
                self.assertIsNotNone(faithful.faithful)
                cloudcli = g.Manager(temp, {**base, 'desktop_backend': 'cloudcli'})
                self.addCleanup(cloudcli.close)
                self.assertIsNone(cloudcli.faithful)
                default = g.Manager(temp, dict(base))
                self.addCleanup(default.close)
                self.assertIsNone(default.faithful)

    def test_registry_backend_roundtrip(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            root = Path(temp)
            (root / 'keys').mkdir()
            registry = mgmt.KeyRegistry(root)
            key_id = 'a' * 64
            registry.issue(key_id, 'laptop', 0, backend='faithful')
            self.assertEqual(registry.backend_policy(key_id), 'faithful')
            registry.update(key_id, 'laptop', 0, backend='cloudcli')
            self.assertEqual(registry.backend_policy(key_id), 'cloudcli')
            self.assertEqual(registry.list()[0]['backend'], 'cloudcli')
            registry.update(key_id, 'laptop', 0, backend=None)
            self.assertIsNone(registry.backend_policy(key_id))
            self.assertIsNone(registry.list()[0]['backend'])


class CleanVpsGateTests(unittest.TestCase):
    """闸1/闸2 拆除：干净 VPS（无 CloudCLI）＋网关默认 faithful 时公网可用。"""

    def make_server(self, extra):
        import datetime
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / 'keys').mkdir()
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'test')])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=365))
                .sign(key, hashes.SHA256()))
        (root / 'cert.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (root / 'key.pem').write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                                         serialization.PrivateFormat.PKCS8,
                                                         serialization.NoEncryption()))
        import server as srv
        config = {'bind': '127.0.0.1', 'port': 0, 'instance': 'test', 'deviceFrpPort': 45999, **extra}
        server = srv.PublicServer(root, config)
        self.addCleanup(server.server_close)
        return root, server

    def test_gate2_devices_constructed_without_cloudcli(self):
        with patch.object(g.Path, 'home', return_value=Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))):
            root, server = self.make_server({'desktop_backend': 'faithful'})
            self.assertIsNone(server.config['cloudcli'])
            self.assertIsNotNone(server.devices)

    def test_gate2_still_closed_without_faithful_default(self):
        with patch.object(g.Path, 'home', return_value=Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))):
            root, server = self.make_server({})
            self.assertIsNone(server.devices)

    def test_gate1_faithful_key_manager_without_cloudcli(self):
        with patch.object(g.Path, 'home', return_value=Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))):
            root, server = self.make_server({'desktop_backend': 'faithful'})
            key_id = 'b' * 64
            server.registry.register(key_id)
            server.registry.update(key_id, '', 0, backend='faithful')
            manager = server.account(key_id, 'windows')
            self.addCleanup(manager.close)
            self.assertIsNotNone(manager.faithful)
            self.assertIsNone(manager.cloudcli)

    def test_cloudcli_pinned_key_still_requires_cloudcli(self):
        with patch.object(g.Path, 'home', return_value=Path(self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))):
            root, server = self.make_server({'desktop_backend': 'faithful'})
            key_id = 'c' * 64
            server.registry.register(key_id)
            server.registry.update(key_id, '', 0, backend='cloudcli')
            with self.assertRaises(g.GatewayError) as caught:
                server.account(key_id, 'windows')
            self.assertEqual(caught.exception.status, 503)


if __name__ == '__main__':
    unittest.main()