"""SafeCode faithful Desktop MCP bridge (VPS side, spawned by Claude Code).

Stdio MCP server registered through --mcp-config. It forwards JSON-RPC lines to
the gateway's unix socket, which answers tools/list from the current Desktop
request and parks tools/call until the client returns the matching tool_result.
The turn token ties this bridge to exactly one Claude turn. No credentials or
tool payloads are stored here; everything crosses the authenticated local socket.
"""
import json
import os
import socket
import sys
import threading


def main():
    path = os.environ.get('SAFECODE_BRIDGE_SOCKET')
    token = os.environ.get('SAFECODE_BRIDGE_TOKEN')
    if not path or not token:
        sys.stderr.write('desktop-bridge: missing socket or token\n')
        return 1
    try:
        if path.startswith('tcp:'):
            host, _, port = path[4:].rpartition(':')
            sock = socket.create_connection((host, int(port)), timeout=10)
        else:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(path)
    except (OSError, ValueError):
        sys.stderr.write('desktop-bridge: gateway socket unavailable\n')
        return 1
    lock = threading.Lock()
    closed = threading.Event()

    def send_line(value):
        data = json.dumps(value, ensure_ascii=False).encode() + b'\n'
        with lock:
            try:
                sock.sendall(data)
            except OSError:
                closed.set()

    def reader():
        pending = b''
        try:
            while not closed.is_set():
                chunk = sock.recv(65536)
                if not chunk:
                    break
                pending += chunk
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    if not line.strip():
                        continue
                    try:
                        frame = json.loads(line)
                    except ValueError:
                        continue
                    if frame.get('op') == 'mcp' and isinstance(frame.get('msg'), dict):
                        with lock:
                            sys.stdout.write(json.dumps(frame['msg'], ensure_ascii=False) + '\n')
                            sys.stdout.flush()
        except OSError:
            pass
        finally:
            closed.set()
            # Unblock the stdin loop so the process can exit with the socket.
            try:
                os.close(0)
            except OSError:
                pass

    threading.Thread(target=reader, daemon=True).start()
    send_line({'op': 'hello', 'token': token})
    try:
        for line in sys.stdin:
            if closed.is_set():
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                send_line({'op': 'mcp', 'msg': msg})
    except (OSError, ValueError):
        pass
    finally:
        closed.set()
        try:
            sock.close()
        except OSError:
            pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())