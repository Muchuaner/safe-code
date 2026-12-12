"""Faithful Claude Desktop proxy backend (VPS side).

Unlike the CloudCLI task-forwarding path, this backend keeps Claude Desktop in
charge of orchestration: the client's system prompt, tool definitions and full
history stay authoritative. The gateway drives the real claude CLI as an
inference engine with native tools disabled, and bridges Desktop's client tools
through a per-turn MCP server (desktop_tool_bridge.py). Tool calls return to
Desktop for execution; the next Messages request carries each tool_result back
to the parked MCP call, so the native tool loop survives across HTTP requests.

This module is bound to its host gateway module at runtime (bind()) to avoid a
circular import and to keep exception classes identical for callers.
"""
import copy
import hashlib
import json
import os
import queue
import re
import select
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

dg = None


def bind(module):
    global dg
    dg = module


if hasattr(socketserver, 'ThreadingUnixStreamServer') and hasattr(socket, 'AF_UNIX'):
    UnixBridgeServer = socketserver.ThreadingUnixStreamServer
else:
    # Windows 测试环境：无 AF_UNIX 时改用回环 TCP；生产 VPS 始终走 Unix socket。
    class UnixBridgeServer(socketserver.ThreadingTCPServer):
        allow_reuse_address = False
        daemon_threads = True


MCP_SERVER = 'desktop'
MCP_PREFIX = 'mcp__' + MCP_SERVER + '__'
PARK_TIMEOUT = 30 * 60          # Desktop may wait for a human approval before running a tool.
TURN_TIMEOUT = 600              # One model batch must finish within this window.
BATCH_GRACE = 15                # All tool calls of one batch must arrive together.
IDLE_TIMEOUT = 30 * 60
USAGE_FIELDS = ('input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens')


def bare_tool_name(name):
    return name[len(MCP_PREFIX):] if isinstance(name, str) and name.startswith(MCP_PREFIX) else name


def transform_block(block):
    if isinstance(block, dict) and block.get('type') in ('tool_use', 'server_tool_use'):
        return {**block, 'name': bare_tool_name(block.get('name'))}
    return block


def estimate_tokens(data):
    """Local count_tokens estimate. The CLI exposes no tokenizer endpoint; the
    gauge only needs a stable approximation of system + tools + messages."""
    def text_tokens(value):
        if not isinstance(value, str) or not value:
            return 0
        cjk = sum(1 for ch in value if '\u2e80' <= ch <= '\u9fff' or '\uf900' <= ch <= '\ufaff'
                  or '\uff00' <= ch <= '\uffef' or '\U00020000' <= ch <= '\U0002ffff')
        return cjk + (len(value) - cjk + 3) // 4

    def block_tokens(block):
        if not isinstance(block, dict):
            return 0
        kind = block.get('type')
        if kind == 'text':
            return text_tokens(block.get('text', ''))
        if kind == 'thinking':
            return text_tokens(block.get('thinking', ''))
        if kind == 'image':
            return 1600
        if kind == 'document':
            source = block.get('source') or {}
            return max(1000, len(source.get('data', '')) // 8) if isinstance(source, dict) else 1000
        if kind == 'tool_use':
            return text_tokens(block.get('name', '')) + text_tokens(json.dumps(block.get('input', {}), ensure_ascii=False))
        if kind == 'tool_result':
            content = block.get('content')
            if isinstance(content, str):
                return text_tokens(content)
            if isinstance(content, list):
                return sum(block_tokens(item) for item in content)
        return 0

    total = 0
    system = data.get('system') if isinstance(data, dict) else None
    if isinstance(system, str):
        total += text_tokens(system)
    elif isinstance(system, list):
        total += sum(block_tokens(item) for item in system)
    tools = data.get('tools') if isinstance(data, dict) else None
    for tool in tools if isinstance(tools, list) else []:
        if isinstance(tool, dict):
            total += text_tokens(tool.get('name', '')) + text_tokens(tool.get('description', ''))
            total += text_tokens(json.dumps(tool.get('input_schema', {}), ensure_ascii=False))
    messages = data.get('messages') if isinstance(data, dict) else None
    for message in messages if isinstance(messages, list) else []:
        if not isinstance(message, dict):
            continue
        total += 4
        content = message.get('content')
        if isinstance(content, str):
            total += text_tokens(content)
        elif isinstance(content, list):
            total += sum(block_tokens(item) for item in content)
    return max(1, total)


class FaithfulMessagesStream:
    """Forwards the CLI's native Anthropic stream events to Desktop verbatim,
    rewriting only the bridged tool names and the advertised model ID."""
    def __init__(self, handler, model, *, send_events=True):
        self.handler = handler
        self.model = model
        self.send_events = send_events
        self.started = False
        self.native_started = False
        self.last_output = time.monotonic()
        self.wire_lock = threading.Lock()
        self.translator = None
        self._text_buf = {}
        self._kind = {}
        turn_id = getattr(handler, 'headers', {}).get(dg.DESKTOP_TURN_HEADER, '')
        self.desktop_turn_id = turn_id if isinstance(turn_id, str) and re.fullmatch(r'[0-9a-f]{32}', turn_id) else None

    def forward(self, event):
        if not self.send_events or not isinstance(event, dict):
            return
        kind = event.get('type')
        if kind not in ('message_start', 'content_block_start', 'content_block_delta',
                        'content_block_stop', 'message_delta', 'message_stop'):
            return
        payload = copy.deepcopy(event)
        if kind == 'message_start':
            message = payload.get('message')
            if isinstance(message, dict):
                message['model'] = self.model
        elif kind == 'content_block_start':
            block = payload.get('content_block')
            if isinstance(block, dict) and block.get('type') in ('tool_use', 'server_tool_use'):
                block['name'] = bare_tool_name(block.get('name'))
            self._kind[payload.get('index')] = (block or {}).get('type')
        translator = self.translator
        if translator is not None:
            index = payload.get('index')
            if kind == 'content_block_delta':
                delta = payload.get('delta', {})
                if delta.get('type') == 'text_delta' and self._kind.get(index) == 'text':
                    self._text_buf[index] = self._text_buf.get(index, '') + delta.get('text', '')
                    return
            elif kind == 'content_block_stop' and index in self._text_buf:
                translated = translator(self._text_buf.pop(index))
                with self.wire_lock:
                    try:
                        self.handler.start_sse()
                        self.handler.send_sse('content_block_delta', {'type': 'content_block_delta', 'index': index,
                                                                   'delta': {'type': 'text_delta', 'text': translated}})
                        self.handler.send_sse(kind, payload)
                        self.started = True
                        self.native_started = True
                        self.last_output = time.monotonic()
                    except OSError:
                        raise ConnectionAbortedError('桌面客户端已断开流式连接。') from None
                return
        with self.wire_lock:
            try:
                self.handler.start_sse()
                self.handler.send_sse(kind, payload)
                self.started = True
                self.native_started = True
                self.last_output = time.monotonic()
            except OSError:
                raise ConnectionAbortedError('桌面客户端已断开流式连接。') from None

    def queue_ping(self):
        if self.send_events and time.monotonic() - self.last_output >= 5:
            with self.wire_lock:
                try:
                    self.handler.start_sse()
                    self.handler.send_sse('ping', {'type': 'ping'})
                    self.started = True
                    self.last_output = time.monotonic()
                except OSError:
                    pass

    def finish(self, response, plan_review=None):
        # Native events (including message_delta/message_stop) were already
        # forwarded live. Only synthesize when the stream opened for a queue
        # ping but the turn itself never produced native events.
        if self.native_started:
            return
        with self.wire_lock:
            for event, payload in dg.sse_response(response):
                self.handler.send_sse(event, payload)

    def disconnected(self):
        connection = self.handler.connection
        try:
            if hasattr(select, 'POLLRDHUP'):
                events = select.POLLRDHUP | select.POLLHUP | select.POLLERR | select.POLLNVAL
                poll = select.poll()
                poll.register(connection, events)
                return any(flags & events for _, flags in poll.poll(0))
            if not select.select([connection], [], [], 0)[0]:
                return False
            with socket.socket(fileno=os.dup(connection.fileno())) as tcp:
                return not tcp.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            return False
        except (OSError, ValueError):
            return True


class ParkedCall:
    def __init__(self, rpc_id, conn, name, args, tool_use_id):
        self.rpc_id = rpc_id
        self.conn = conn
        self.name = name
        self.args = args
        self.tool_use_id = tool_use_id
        self.created = time.monotonic()


class BridgeConn:
    """One authenticated MCP bridge connection (newline-delimited JSON)."""
    def __init__(self, wfile, lock):
        self.wfile = wfile
        self.lock = lock
        self.turn = None
        self.closed = False

    def send(self, msg):
        data = json.dumps({'op': 'mcp', 'msg': msg}, ensure_ascii=False).encode() + b'\n'
        with self.lock:
            if self.closed:
                raise OSError('bridge closed')
            self.wfile.write(data)
            self.wfile.flush()


class FaithfulTurn:
    """One spawned claude process. It stays alive while MCP tool calls are
    parked, and exits once the turn completes (stdin was closed after the
    single user message, mirroring the upstream daemon contract)."""
    def __init__(self, backend, conversation, token):
        self.backend = backend
        self.conversation = conversation
        self.token = token
        self.turn_id = 'desktop_' + uuid.uuid4().hex
        self.desktop_turn_id = None
        self.child = None
        self.events = queue.Queue(maxsize=8192)
        self.bridges = set()
        self.pending = {}
        self.tools = []
        self.stream = dg.StreamMessage()
        self.usage = {}
        self.message_id = None
        self.usage_model = None
        self.exited = False
        self.exit_code = None
        self.stderr_tail = ''
        self.created = time.monotonic()
        self.lock = threading.Lock()

    def reader(self):
        try:
            for raw in self.child.stdout:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    self.events.put({'op': 'event', 'line': obj}, timeout=5)
        except (OSError, ValueError, queue.Full):
            pass
        finally:
            code = self.child.wait()
            for pipe in (self.child.stdout, self.child.stderr, self.child.stdin):
                try:
                    pipe.close()
                except OSError:
                    pass
            self.exit_code = code
            self.exited = True
            self.backend._release_slot(self)
            try:
                self.events.put_nowait({'op': 'exit', 'code': code})
            except queue.Full:
                pass

    def stderr_reader(self):
        try:
            for raw in self.child.stderr:
                self.stderr_tail = (self.stderr_tail + raw.decode('utf-8', 'replace'))[-8000:]
        except (OSError, ValueError):
            pass

    def kill(self):
        self.backend._release_slot(self)
        if self.child and self.child.poll() is None:
            try:
                if hasattr(os, 'killpg'):
                    os.killpg(self.child.pid, signal.SIGTERM)
                    try:
                        self.child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(self.child.pid, signal.SIGKILL)
                        self.child.wait()
                else:
                    self.child.terminate()
                    try:
                        self.child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.child.kill()
                        self.child.wait()
            except (OSError, ProcessLookupError):
                pass
        self.exited = True
        with self.lock:
            bridges = list(self.bridges)
            self.bridges.clear()
        for conn in bridges:
            conn.closed = True


class FaithfulConversation:
    def __init__(self, backend, scope, transient):
        self.backend = backend
        self.scope = scope
        self.transient = transient
        self.client_id = 'desktop_' + uuid.uuid4().hex
        self.session_id = None
        self.checkpoint = None
        self.expected = None
        self.incoming = None
        self.pending = {}
        self.turn = None
        self.handling = False
        self.last_used = time.monotonic()
        self.lock = threading.Lock()

    def close(self):
        if self.turn is not None:
            self.turn.kill()
            self.backend.forget_turn(self.turn)
            self.turn = None
        self.pending = {}


class BridgeHandler(socketserver.StreamRequestHandler):
    def handle(self):
        backend = self.server.backend
        conn = BridgeConn(self.wfile, threading.Lock())
        try:
            for raw in self.rfile:
                line = raw.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get('op') == 'hello':
                    turn = backend.turn_by_token(frame.get('token'))
                    if turn is None or turn.exited:
                        return
                    conn.turn = turn
                    with turn.lock:
                        turn.bridges.add(conn)
                    continue
                if frame.get('op') == 'mcp' and conn.turn is not None and isinstance(frame.get('msg'), dict):
                    backend.handle_mcp(conn, frame['msg'])
        except (OSError, ValueError):
            pass
        finally:
            conn.closed = True
            turn = conn.turn
            if turn is not None:
                with turn.lock:
                    turn.bridges.discard(conn)


class FaithfulBackend:
    """Drives the real claude CLI per turn and parks Desktop tool calls."""
    def __init__(self, directory, config):
        self.directory = Path(directory)
        self.config = config
        self.claude_path = config.get('claudePath') or str(Path.home() / '.local/bin/claude')
        # Unix socket paths are limited to ~108 bytes; keep the state path short.
        self.state = Path.home() / '.local/state/scfd' / hashlib.sha256(str(self.directory).encode()).hexdigest()[:12]
        self.state.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.socket_path = str(self.state / 'b.sock')
        self.unix_socket = hasattr(socket, 'AF_UNIX')
        if self.unix_socket and Path(self.socket_path).exists():
            Path(self.socket_path).unlink()
        self.conversations = []
        self.turns = {}
        self.lock = threading.RLock()
        self.slots = threading.BoundedSemaphore(int(config.get('faithfulSlots', 2)))
        self.open_live_usage = None
        self.attach_live_usage = None
        self.requires_budget_abort = None
        self.caps = None
        self.caps_lock = threading.Lock()
        self._catalog = None
        self._catalog_lock = threading.Lock()
        self.closed = False
        if Path(self.socket_path).exists():
            Path(self.socket_path).unlink()
        self.socket_server = UnixBridgeServer(self.socket_path if self.unix_socket else ('127.0.0.1', 0), BridgeHandler)
        if not self.unix_socket:
            self.socket_path = 'tcp:127.0.0.1:%d' % self.socket_server.server_address[1]
        self.socket_server.backend = self
        self.socket_server.daemon_threads = True
        threading.Thread(target=self.socket_server.serve_forever, daemon=True).start()
        threading.Thread(target=self.cleanup_loop, daemon=True).start()

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        self.closed = True
        with self.lock:
            conversations = list(self.conversations)
            self.conversations.clear()
            turns = list(self.turns.values())
            self.turns.clear()
        for conversation in conversations:
            conversation.close()
        for turn in turns:
            turn.kill()
        try:
            self.socket_server.shutdown()
            self.socket_server.server_close()
        except OSError:
            pass
        try:
            if self.unix_socket:
                Path(self.socket_path).unlink(missing_ok=True)
        except OSError:
            pass

    def cleanup_loop(self):
        while not self.closed:
            time.sleep(30)
            now = time.monotonic()
            with self.lock:
                stale = [c for c in self.conversations
                         if not c.handling and now - c.last_used > IDLE_TIMEOUT]
                for conversation in stale:
                    self.conversations.remove(conversation)
            for conversation in stale:
                conversation.close()

    def forget_turn(self, turn):
        with self.lock:
            self.turns.pop(turn.token, None)

    def turn_by_token(self, token):
        with self.lock:
            return self.turns.get(token)

    def capabilities(self):
        with self.caps_lock:
            if self.caps is not None:
                return self.caps
            try:
                help_text = subprocess.run([self.claude_path, '--help'], capture_output=True, timeout=25,
                                           text=True).stdout
            except (OSError, subprocess.TimeoutExpired):
                raise dg.GatewayError('VPS 上的 Claude Code 不可用，无法启动忠实代理。', 503) from None
            if '--tools' not in help_text or '--strict-mcp-config' not in help_text:
                raise dg.GatewayError('VPS 的 Claude Code 版本过旧，无法限制原生工具。', 503)
            self.caps = {
                'partial': '--include-partial-messages' in help_text,
                'permissionPrompts': '--permission-prompts' in help_text,
                'effort': '--effort' in help_text,
                'systemPrompt': '--system-prompt ' in help_text or '--system-prompt\n' in help_text,
                'appendSystem': '--append-system-prompt' in help_text,
                'noPersistence': '--no-session-persistence' in help_text,
            }
            return self.caps

    def make_stream(self, handler, data):
        return FaithfulMessagesStream(handler, data.get('model'), send_events=bool(data.get('stream')))

    def catalog(self, allowed=None):
        with self._catalog_lock:
            if self._catalog is None:
                self._catalog = dg.native_model_catalog()
            result = copy.deepcopy(self._catalog)
        if allowed is not None:
            permitted = set(allowed)
            result['data'] = [m for m in result['data'] if m.get('id') in permitted]
            result['has_more'] = False
            result['first_id'] = result['data'][0]['id'] if result['data'] else None
            result['last_id'] = result['data'][-1]['id'] if result['data'] else None
        return result

    def count_tokens(self, data):
        return estimate_tokens(data if isinstance(data, dict) else {})

    def stop_desktop_turn(self, turn_id):
        with self.lock:
            turns = list(self.turns.values())
        for turn in turns:
            if turn.desktop_turn_id == turn_id and not turn.exited:
                turn.kill()
                self.forget_turn(turn)
                conversation = turn.conversation
                conversation.pending = {}
                conversation.turn = None
                with self.lock:
                    if conversation in self.conversations:
                        self.conversations.remove(conversation)
                return True
        return False

    # -- MCP bridge --------------------------------------------------------
    def handle_mcp(self, conn, msg):
        turn = conn.turn
        rpc_id = msg.get('id')
        method = msg.get('method')
        params = msg.get('params') if isinstance(msg.get('params'), dict) else {}
        if rpc_id is None:
            return

        def reply(result=None, error=None):
            payload = {'jsonrpc': '2.0', 'id': rpc_id}
            if error is not None:
                payload['error'] = error
            else:
                payload['result'] = result
            try:
                conn.send(payload)
            except OSError:
                pass

        if method == 'initialize':
            return reply({'protocolVersion': params.get('protocolVersion') or '2025-06-18',
                          'capabilities': {'tools': {}},
                          'serverInfo': {'name': 'safecode-desktop', 'version': '1'}})
        if method == 'ping':
            return reply({})
        if method == 'tools/list':
            return reply({'tools': turn.tools})
        if method == 'tools/call':
            name = params.get('name')
            if not any(t['name'] == name for t in turn.tools):
                return reply({'content': [{'type': 'text', 'text': 'No such Desktop tool is available.'}], 'isError': True})
            meta = params.get('_meta') if isinstance(params.get('_meta'), dict) else {}
            tool_use_id = meta.get('claudecode/toolUseId')
            args = params.get('arguments') if isinstance(params.get('arguments'), dict) else {}
            external_id = tool_use_id if isinstance(tool_use_id, str) and tool_use_id else 'call_' + uuid.uuid4().hex
            with turn.lock:
                if turn.exited:
                    return reply({'content': [{'type': 'text', 'text': 'Desktop tool turn already ended.'}], 'isError': True})
                turn.pending[external_id] = ParkedCall(rpc_id, conn, name, args,
                                                       tool_use_id if isinstance(tool_use_id, str) else None)
            try:
                turn.events.put_nowait({'op': 'toolcall', 'id': external_id})
            except queue.Full:
                pass
            return
        return reply(error={'code': -32601, 'message': 'method not found'})

    def submit_results(self, turn, supplied):
        """Route Desktop tool_result blocks to their parked MCP calls."""
        with turn.lock:
            pending = dict(turn.pending)
        for external_id, call in pending.items():
            result = supplied[external_id]
            content = []
            for block in dg.blocks(result.get('content', '')):
                if block.get('type') == 'text':
                    content.append({'type': 'text', 'text': block.get('text', '')})
                elif block.get('type') == 'image':
                    source = block.get('source') or {}
                    content.append({'type': 'image', 'mimeType': source.get('media_type', 'image/png'),
                                    'data': source.get('data', '')})
            payload = {'content': content or [{'type': 'text', 'text': '(no output)'}]}
            if result.get('is_error'):
                payload['isError'] = True
            try:
                call.conn.send({'jsonrpc': '2.0', 'id': call.rpc_id, 'result': payload})
            except OSError:
                raise dg.GatewayError('工具桥接已断开，请重新开始对话。', 409) from None
            with turn.lock:
                turn.pending.pop(external_id, None)

    # -- request entry -----------------------------------------------------
    def local_reply(self, model, text):
        return {'id': 'msg_' + uuid.uuid4().hex, 'type': 'message', 'role': 'assistant', 'model': model,
                'content': [{'type': 'text', 'text': text}] if text else [],
                'stop_reason': 'end_turn', 'stop_sequence': None,
                'usage': dict.fromkeys(USAGE_FIELDS, 0)}

    def run(self, manager, data, context_1m, session_header, stream=None, *, check_model=None, permission_mode=None):
        requested_model = data.get('model') if isinstance(data, dict) else None
        data = dg.validate_request(data)
        if check_model is not None:
            check_model(requested_model)
        dg.diagnostic(stage='faithful_turn')
        if context_1m and not data['model'].endswith('[1m]'):
            data = {**data, 'model': data['model'] + '[1m]'}
        scope = dg.conversation_scope(data, session_header)
        messages = data['messages']
        latest = dg.blocks(messages[-1]['content'])
        attachments = any(b.get('type') in ('image', 'document') for b in latest)
        if not attachments and dg.desktop_model_probe(data, messages, latest):
            return self.local_reply(requested_model, 'OK')
        if not attachments and len(messages) == 1 and not data.get('tools'):
            text = '\n'.join(b.get('text', '') for b in latest if b.get('type') == 'text')
            title = dg.cloudcli_title_response(text, data)
            if title is not None:
                return self.local_reply(requested_model, title)
        if not attachments and dg.desktop_suggestion(messages):
            return self.local_reply(requested_model, '')
        side = dg.desktop_side_question(data)
        transient = bool(side) or dg.auxiliary_request(data, scope)
        if side or transient:
            data = {**data, 'tools': []}
        supplied = {b.get('tool_use_id'): b for b in latest if b.get('type') == 'tool_result'}
        results = set(supplied)
        prefix = dg.history_signature(messages[:-1], scope)
        tail = dg.history_signature(messages[-3:-1], scope) if len(messages) == 3 else None
        request_id = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest() if scope else ''
        with self.lock:
            if results:
                candidates = [c for c in self.conversations
                              if c.scope == scope and c.turn is not None and not c.turn.exited
                              and results == set(c.turn.pending)]
                if len(candidates) != 1:
                    raise dg.GatewayError('工具会话已过期，请重新开始对话。', 409)
                conversation = candidates[0]
                if conversation.handling:
                    raise dg.GatewayError('当前对话已有请求正在运行，请等待完成。', 409)
            else:
                if not transient and any(not c.transient and c.scope == scope
                                         and (scope or (len(messages) > 1 and c.incoming == prefix))
                                         for c in self.conversations):
                    raise dg.GatewayError('当前对话已有请求正在运行，请等待完成。', 409)
                conversation = FaithfulConversation(self, scope, transient)
                conversation.incoming = prefix
                if not transient:
                    previous, cached = manager.history.previous(scope, prefix if len(messages) > 1 else None,
                                                                tail, request_id)
                    if cached is not None:
                        return cached
                    if previous:
                        conversation.client_id, conversation.session_id, conversation.checkpoint = previous
                self.conversations.append(conversation)
            conversation.handling = True
        turn = None
        try:
            if results:
                turn = conversation.turn
                self.submit_results(turn, supplied)
            else:
                turn = self._spawn(manager, conversation, data, stream)
            response = self._drive(manager, conversation, turn, data, stream, requested_model)
            response['model'] = requested_model
            conversation.pending = dict(turn.pending)
            if not turn.pending and conversation.session_id and not transient:
                last_exchange = [messages[-1], {'role': 'assistant', 'content': response['content']}]
                manager.history.save(conversation, dg.history_signature(last_exchange, scope), request_id, response)
            return response
        except Exception:
            conversation.close()
            raise
        finally:
            with self.lock:
                conversation.handling = False
                if not conversation.pending:
                    if conversation in self.conversations:
                        self.conversations.remove(conversation)
                    if turn is not None:
                        self.forget_turn(turn)
                        conversation.turn = None

    # -- process management ------------------------------------------------
    def _spawn(self, manager, conversation, data, stream):
        caps = self.capabilities()
        content = dg.blocks(data['messages'][-1]['content'])
        if manager.review_prompt is not None and not any(b.get('type') == 'tool_result' for b in content):
            task = '\n'.join(b.get('text', '') for b in content if b.get('type') == 'text')
            if task:
                reviewed = manager.review_prompt(task)
                if reviewed != task:
                    content = [b for b in content if b.get('type') != 'text']
                    content.insert(0, {'type': 'text', 'text': reviewed})
        if conversation.session_id:
            manager.history.consume(conversation)
        if not self.slots.acquire(blocking=False):
            raise dg.GatewayError('忠实代理的并发名额已满，请稍后重试。', 429)
        token = uuid.uuid4().hex
        turn = FaithfulTurn(self, conversation, token)
        turn.has_slot = True
        turn.desktop_turn_id = getattr(stream, 'desktop_turn_id', None)
        system = '\n'.join(b.get('text', '') for b in dg.blocks(data.get('system', '')) if b.get('type') == 'text')
        tools = [] if data.get('tool_choice', {}).get('type') == 'none' else data.get('tools', [])
        turn.tools = [{'name': t['name'], 'description': t.get('description', ''), 'inputSchema': t['input_schema']}
                      for t in tools]
        if not conversation.session_id and len(data['messages']) > 1:
            # Migrating an existing Desktop chat: preserve roles and tool results
            # without fabricating a CLI transcript or login state.
            content.insert(0, {'type': 'text', 'text': 'Previous conversation (JSON, preserve roles and tool results):\n'
                               + json.dumps(data['messages'][:-1], ensure_ascii=False)})
        args = [self.claude_path, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json',
                '--verbose', '--model', data['model'], '--permission-mode', 'dontAsk',
                '--tools', '', '--strict-mcp-config', '--disallowedTools', 'AskUserQuestion']
        if caps['partial']:
            args += ['--include-partial-messages']
        if caps['permissionPrompts']:
            args += ['--permission-prompts', 'none']
        effort = data.get('output_config', {}).get('effort')
        if caps['effort'] and effort:
            args += ['--effort', effort]
        if conversation.session_id:
            args += ['--resume', conversation.session_id]
        if system:
            # Default append keeps the CLI's native identity prompt (lower upstream
            # fingerprint risk); full replacement is opt-in for maximum fidelity.
            replace = self.config.get('faithfulSystemPrompt') == 'replace' and caps['systemPrompt']
            args += ['--system-prompt', system] if replace else ['--append-system-prompt', system]
        env = {k: v for k, v in os.environ.items() if not k.startswith(('SSH_', 'SSH2_', 'SUDO_'))}
        env['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(data['max_tokens'])
        if turn.tools:
            bridge = str(Path(__file__).resolve().parent / 'desktop_tool_bridge.py')
            mcp_config = {'mcpServers': {MCP_SERVER: {'command': sys.executable, 'args': [bridge],
                          'env': {'SAFECODE_BRIDGE_SOCKET': self.socket_path, 'SAFECODE_BRIDGE_TOKEN': token}}}}
            args += ['--allowedTools', 'mcp__' + MCP_SERVER, '--mcp-config', json.dumps(mcp_config, ensure_ascii=False)]
            env['MCP_TOOL_TIMEOUT'] = str(PARK_TIMEOUT * 1000)
            env['CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH'] = str(max(2048, *(len(t['description']) for t in turn.tools)))
        if conversation.transient and caps['noPersistence']:
            args += ['--no-session-persistence']
        cwd = self.state / 'c' / conversation.client_id.removeprefix('desktop_')[:20]
        cwd.mkdir(parents=True, mode=0o700, exist_ok=True)
        try:
            turn.child = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, env=env, cwd=str(cwd), start_new_session=True)
        except OSError:
            self.slots.release()
            turn.has_slot = False
            raise dg.GatewayError('无法启动 VPS 上的 Claude Code。', 503) from None
        with self.lock:
            self.turns[token] = turn
        conversation.turn = turn
        threading.Thread(target=turn.reader, daemon=True).start()
        threading.Thread(target=turn.stderr_reader, daemon=True).start()
        try:
            turn.child.stdin.write(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': content}},
                                              ensure_ascii=False).encode() + b'\n')
            turn.child.stdin.flush()
            turn.child.stdin.close()
        except OSError:
            turn.kill()
            raise dg.GatewayError('无法向 VPS 上的 Claude Code 发送本轮消息。', 502) from None
        manager.started += 1
        return turn

    def _release_slot(self, turn):
        if getattr(turn, 'has_slot', False):
            turn.has_slot = False
            self.slots.release()

    def _drive(self, manager, conversation, turn, data, stream, requested_model):
        turn.stream = dg.StreamMessage()
        deadline = time.monotonic() + TURN_TIMEOUT
        dispatch_ms = int(time.time() * 1000)
        meter = self.open_live_usage() if self.open_live_usage is not None else None
        if meter is not None and self.attach_live_usage is not None:
            self.attach_live_usage(meter)
        last_poll = 0.0
        batch_deadline = None
        truncated = False
        native_error = None
        provider_status = None
        stop = 'end_turn'
        content = []
        while True:
            if stream is not None and stream.send_events and stream.disconnected():
                raise ConnectionAbortedError('桌面客户端已断开，本轮忠实代理已停止。')
            now = time.monotonic()
            if now - last_poll >= 2:
                last_poll = now
                if meter is not None:
                    if conversation.session_id:
                        meter.bind_native(conversation.session_id)
                    if meter.poll(conversation.session_id, dispatch_ms):
                        raise dg.GatewayError('余额不足。', 402)
                elif self.requires_budget_abort is not None and self.requires_budget_abort():
                    raise dg.GatewayError('余额不足。', 402)
            remaining = min(deadline, batch_deadline or deadline) - now
            if remaining <= 0:
                if batch_deadline is not None:
                    raise dg.GatewayError('VPS 上的 Claude Code 未完整返回本批工具调用。', 502)
                raise dg.GatewayError('等待 VPS 上的 Claude Code 响应超时。', 504)
            try:
                event = turn.events.get(timeout=max(0.05, remaining))
            except queue.Empty:
                continue
            op = event.get('op')
            if op == 'event':
                line = event['line']
                if line.get('session_id'):
                    conversation.session_id = line['session_id']
                kind = line.get('type')
                if kind == 'stream_event':
                    native = line.get('event', {})
                    turn.stream.feed(native)
                    if native.get('type') == 'message_start':
                        message = native.get('message', {})
                        turn.message_id = message.get('id')
                        turn.usage_model = message.get('model')
                        turn.usage = message.get('usage', {}).copy()
                    elif native.get('type') == 'message_delta':
                        for key, value in native.get('usage', {}).items():
                            if isinstance(value, int):
                                turn.usage[key] = max(turn.usage.get(key, 0), value)
                            elif key == 'cache_creation' and isinstance(value, dict):
                                turn.usage[key] = value
                    if turn.message_id:
                        manager.count_usage({'id': turn.message_id, 'usage': turn.usage, 'model': turn.usage_model},
                                            turn.turn_id)
                    if stream is not None:
                        stream.forward(native)
                elif kind == 'assistant':
                    if line.get('isApiErrorMessage') or line.get('error'):
                        native_error = line.get('error')
                        provider_status = dg.anthropic_error(line) or provider_status
                        for block in dg.blocks(line.get('message', {}).get('content', [])):
                            if isinstance(block, dict) and block.get('type') == 'text':
                                provider_status = dg.anthropic_error(line, block.get('text')) or provider_status
                        continue
                    message = line.get('message', {})
                    content = message.get('content', [])
                    if turn.message_id != message.get('id'):
                        turn.usage = {}
                        turn.message_id = message.get('id')
                    for key, value in message.get('usage', {}).items():
                        if isinstance(value, int):
                            turn.usage[key] = max(turn.usage.get(key, 0), value)
                        elif key == 'cache_creation' and isinstance(value, dict):
                            turn.usage[key] = value
                    manager.count_usage({'id': turn.message_id, 'usage': turn.usage, 'model': message.get('model')},
                                        turn.turn_id)
                elif kind == 'result':
                    manager.record_result(turn.turn_id, line.get('usage', {}))
                    if line.get('is_error'):
                        status = dg.anthropic_error(line) or provider_status
                        if native_error == 'max_output_tokens' or (native_error is None and status is None
                                and (turn.stream.stop == 'max_tokens' or line.get('stop_reason') == 'max_tokens')):
                            truncated = True
                            content = turn.stream.partial()
                        else:
                            raise dg.GatewayError('VPS 上的 Claude Code 未能完成模型请求。', status or 502)
                    stop = 'max_tokens' if truncated else 'end_turn'
                    if not truncated:
                        content = turn.stream.partial() or content
                    break
            elif op == 'exit':
                if (event.get('code') != 0) and not truncated:
                    raise dg.GatewayError('VPS 上的 Claude Code 异常退出，请检查其运行状态。', 502)
                if turn.pending or turn.stream.stop == 'tool_use':
                    raise dg.GatewayError('VPS 上的 Claude Code 在完整返回本批工具调用前已退出。', 502)
                stop = 'max_tokens' if truncated else 'end_turn'
                content = turn.stream.partial() or content
                break
            # A parked batch completes when every streamed tool_use has its MCP call.
            streamed_tools = turn.stream.stop == 'tool_use'
            if (turn.pending or streamed_tools) and batch_deadline is None:
                batch_deadline = time.monotonic() + BATCH_GRACE
            if streamed_tools and turn.pending:
                partial = turn.stream.partial()
                expected = [b for b in partial if b.get('type') == 'tool_use']
                if expected and self._batch_complete(turn, expected):
                    content = [transform_block(b) for b in partial]
                    stop = 'tool_use'
                    break
        if not content and stop not in ('max_tokens', 'tool_use'):
            raise dg.GatewayError('VPS 上的 Claude Code 未返回回复内容。', 502)
        usage = {**turn.usage, **{k: int(turn.usage.get(k, 0)) for k in USAGE_FIELDS}}
        response = {'id': turn.message_id or 'msg_' + uuid.uuid4().hex, 'type': 'message', 'role': 'assistant',
                    'model': requested_model, 'content': content, 'stop_reason': stop, 'stop_sequence': None,
                    'usage': usage}
        translator = manager.answer_translator() if manager.answer_translator else None
        if translator is not None:
            for block in response['content']:
                if isinstance(block, dict) and block.get('type') == 'text':
                    block['text'] = translator(block.get('text', ''))
        conversation.expected = dg.history_signature(data['messages'] + [{'role': 'assistant', 'content': content}],
                                                       conversation.scope)
        conversation.last_used = time.monotonic()
        return response

    def _batch_complete(self, turn, expected):
        with turn.lock:
            pending = dict(turn.pending)
        by_native = {call.tool_use_id: key for key, call in pending.items() if call.tool_use_id}
        if all(block['id'] in by_native for block in expected):
            return True
        # Older CLI builds may omit _meta toolUseId: match by name and arguments.
        unmatched = [block for block in expected if block['id'] not in by_native]
        loose = [(key, call) for key, call in pending.items() if not call.tool_use_id]
        if len(unmatched) != len(loose):
            return False
        for block in unmatched:
            name = bare_tool_name(block.get('name'))
            args = json.dumps(block.get('input', {}), sort_keys=True, ensure_ascii=False)
            match = next((key for key, call in loose
                          if call.name == name and json.dumps(call.args, sort_keys=True, ensure_ascii=False) == args), None)
            if match is None:
                return False
            loose = [(key, call) for key, call in loose if key != match]
            with turn.lock:
                call = turn.pending.pop(match)
                call.tool_use_id = block['id']
                turn.pending[block['id']] = call
        return True