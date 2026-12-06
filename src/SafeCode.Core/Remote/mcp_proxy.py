"""SafeCode MCP proxy (VPS side).

Stdio MCP server registered in the CloudCLI project .mcp.json. Forwards
tools/list and tools/call over the authenticated SafeCode control channel to a
local bridge, which invokes the user's opted-in local MCP servers. Local MCP
credentials stay on the client; only tool I/O crosses, via the VPS model loop.
"""
import json
from time import monotonic

PREFIX = 'mcp__local__'
CALL_TIMEOUT = 60


def prefixed(server, tool):
    # A leading delimiter cannot occur in a legacy name with a nonempty
    # server. Length framing also handles a server ending in an underscore.
    if '__' in server or server.endswith('_'):
        return f'{PREFIX}__{len(server)}__{server}__{tool}'
    return PREFIX + server + '__' + tool


def parse_prefixed(name):
    if not isinstance(name, str) or not name.startswith(PREFIX):
        return None
    rest = name[len(PREFIX):]
    if rest.startswith('__'):
        length, _, rest = rest[2:].partition('__')
        try:
            size = int(length)
        except ValueError:
            return None
        server, sep, tool = rest[:size], rest[size:size + 2], rest[size + 2:]
    else:
        server, sep, tool = rest.partition('__')
    if not server or sep != '__' or not tool or prefixed(server, tool) != name:
        return None
    return server, tool


def filter_servers(offered, allowed):
    allowed = set(allowed or [])
    return [s for s in offered if isinstance(s, str) and s in allowed]


class McpProxy:
    """Protocol core; each transport operation enforces its timeout in seconds."""

    def __init__(self, transport, allowed):
        self.transport = transport
        self.allowed = list(allowed or [])

    def list_tools(self):
        if not self.allowed:
            return []
        deadline = monotonic() + CALL_TIMEOUT
        servers = filter_servers(self.transport.servers(timeout=CALL_TIMEOUT), self.allowed)
        tools = []
        for server in servers:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError()
            for tool in self.transport.tools(server, timeout=remaining):
                name = tool.get('name') if isinstance(tool, dict) else None
                if isinstance(name, str) and name:
                    tools.append({**tool, 'name': prefixed(server, name)})
        return tools

    def call_tool(self, name, arguments):
        parsed = parse_prefixed(name)
        if parsed is None:
            return {'isError': True, 'content': [{'type': 'text', 'text': 'unknown proxied tool'}]}
        server, tool = parsed
        if server not in self.allowed:
            return {'isError': True, 'content': [{'type': 'text', 'text': 'server not opted in'}]}
        try:
            return self.transport.call(server, tool, arguments, timeout=CALL_TIMEOUT)
        except TimeoutError:
            return {'isError': True, 'content': [{'type': 'text', 'text': 'local MCP call timed out'}]}
        except (OSError, ValueError):
            return {'isError': True, 'content': [{'type': 'text', 'text': 'local bridge unavailable'}]}


def serve(stdin, stdout, proxy):
    """Minimal stdio JSON-RPC loop for the MCP proxy server entrypoint."""
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(req, dict) or req.get('jsonrpc') != '2.0':
            continue
        rid, method = req.get('id'), req.get('method')
        if type(rid) not in (str, int) or not isinstance(method, str):
            continue
        response = {'jsonrpc': '2.0', 'id': rid}
        params = req.get('params', {})
        arguments = params.get('arguments', {}) if isinstance(params, dict) else None
        if not isinstance(params, dict) or (method == 'tools/call' and not isinstance(arguments, dict)):
            response['error'] = {'code': -32602, 'message': 'invalid params'}
        elif method == 'initialize':
            response['result'] = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                                  'serverInfo': {'name': 'safecode-mcp-proxy', 'version': '1'}}
        elif method == 'tools/list':
            try:
                response['result'] = {'tools': proxy.list_tools()}
            except (OSError, EOFError, ValueError, TypeError):
                response['error'] = {'code': -32000, 'message': 'local MCP discovery unavailable'}
        elif method == 'tools/call':
            response['result'] = proxy.call_tool(params.get('name'), arguments)
        elif method == 'ping':
            response['result'] = {}
        else:
            response['error'] = {'code': -32601, 'message': 'method not found'}
        stdout.write(json.dumps(response) + '\n')
        stdout.flush()


def main(argv=None):
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    servers = []
    if '--servers' in argv:
        servers = [s for s in argv[argv.index('--servers') + 1].split(',') if s]
    raise SystemExit('transport pending real-VPS verification')


if __name__ == '__main__':
    main()
