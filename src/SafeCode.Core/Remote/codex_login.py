"""Run one interactive Codex login as the VPS work user. Only the login URL
and fixed status codes may leave this module. Never relay raw CLI output."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit


def command(entry, node, bundled):
    if not entry.pw_uid:
        raise ValueError('请先配置非 root 工作用户。')
    home = Path(entry.pw_dir)
    cli = home / '.local/bin/codex'
    if not cli.exists() and not cli.is_symlink():
        cli = bundled
    if not cli.is_file() or not os.access(cli, os.X_OK):
        return None
    # No desktop session, browser executable search path or inherited API keys.
    # The node directory supports the CLI launcher bundled with CloudCLI.
    env = dict(HOME=str(home), USER=entry.pw_name, LOGNAME=entry.pw_name,
               LANG='C.UTF-8', PATH=str(node / 'bin'), BROWSER='/bin/true', NO_COLOR='1')
    options = dict(cwd=home, env=env, user=entry.pw_uid, group=entry.pw_gid, extra_groups=[],
                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                   start_new_session=True, umask=0o077)
    return ['/usr/bin/setpriv', '--no-new-privs', str(cli), 'login'], options


def status(cmd):
    if not cmd:
        return 'missing'
    args, options = cmd
    try:
        result = subprocess.run([*args, 'status'], timeout=8, **options)
    except (OSError, subprocess.TimeoutExpired):
        return 'unknown'
    if result.returncode == 0 and b'Logged in' in result.stdout:
        return 'signedIn'
    if b'Not logged in' in result.stdout:
        return 'signedOut'
    return 'unknown'


def login_url(line):
    match = re.search(rb'https://auth\.openai\.com/oauth/authorize\?[!-~]+', line)
    if not match:
        return None
    url = match[0].decode('ascii')
    parsed = urlsplit(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    if (parsed.fragment or query.get('redirect_uri') not in
            (['http://localhost:1455/auth/callback'], ['http://127.0.0.1:1455/auth/callback'])
            or query.get('response_type') != ['code'] or query.get('code_challenge_method') != ['S256']
            or any(len(query.get(k, [])) != 1 or not query[k][0] for k in ('state', 'code_challenge', 'client_id'))):
        return None
    return url


def emit(state, url=None):
    print(json.dumps({'state': state, **({'url': url} if url else {})}), flush=True)


def stop_child(process):
    if process.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    process.stdout.close()


def wait_for_login(cmd, cancel, timeout=300):
    args, options = cmd
    process = subprocess.Popen(args, **options)
    deadline = time.monotonic() + timeout
    sent = False
    pending = b''
    try:
        with selectors.DefaultSelector() as monitor:
            monitor.register(cancel, selectors.EVENT_READ)
            monitor.register(process.stdout, selectors.EVENT_READ)
            while True:
                ready = monitor.select(max(0, deadline - time.monotonic()))
                if not ready or time.monotonic() >= deadline:
                    return 'expired'
                # SSH channel EOF also cancels an abandoned login.
                if any(key.fileobj is cancel for key, _ in ready):
                    return 'cancelled'
                block = os.read(process.stdout.fileno(), 4096)
                if not block:
                    break
                if sent:
                    continue
                pending += block
                if len(pending) > 16384:
                    return 'invalid'
                while b'\n' in pending:
                    line, pending = pending.split(b'\n', 1)
                    if b'https://' not in line:
                        continue
                    url = login_url(line)
                    if not url:
                        return 'invalid'
                    emit('waiting', url)
                    sent = True
                    break
        if process.wait(timeout=3) != 0 or not sent:
            return 'failed'
        return 'signedIn' if status(cmd) == 'signedIn' else 'unverified'
    finally:
        stop_child(process)


def sign_in(cmd, lock_path):
    def interrupted(*_):
        raise SystemExit(1)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupted)
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'busy'
        previous = status(cmd)
        if previous != 'signedOut':
            return previous
        # Do not let the CLI take over a previous user's pending callback.
        try:
            with socket.socket() as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                probe.bind(('127.0.0.1', 1455))
        except OSError:
            return 'busy'
        return wait_for_login(cmd, sys.stdin.buffer)
