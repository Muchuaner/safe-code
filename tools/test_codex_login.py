"""Local CLI/pipe fixtures only. No live account, sign-in or external network."""
import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/SafeCode.Core/Remote'))
import agent
import codex_login as login

LINK = ('https://auth.openai.com/oauth/authorize?response_type=code&client_id=fixture'
        '&redirect_uri=http%3A%2F%2Flocalhost%3A1455%2Fauth%2Fcallback'
        '&code_challenge=example&code_challenge_method=S256&state=fixture')


class CodexLogin(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.entry = SimpleNamespace(pw_name='fixture', pw_dir=str(self.root), pw_uid=501, pw_gid=501)
        self.bundled = self.root / 'cloudcli/bin/codex'
        self.cli = self.root / '.local/bin/codex'

    def test_command_uses_work_user_and_does_not_inherit_desktop_or_api_environment(self):
        def get():
            return login.command(self.entry, self.root / 'node', self.bundled)
        self.assertIsNone(get())
        with patch.dict(os.environ, DISPLAY=':1', OPENAI_API_KEY='fixture', BROWSER='browser'):
            for path in (self.bundled, self.cli):
                path.parent.mkdir(parents=True)
                path.touch(mode=0o755)
                args, options = get()
                self.assertEqual(args[-2:], [str(path), 'login'])
                self.assertEqual(options['user'], self.entry.pw_uid)
                self.assertEqual(options['extra_groups'], [])
                self.assertEqual(options['cwd'], self.root)
                env = options['env']
                self.assertEqual(env['HOME'], str(self.root))
                self.assertEqual(env['BROWSER'], '/bin/true')
                self.assertNotIn('DISPLAY', env)
                self.assertNotIn('OPENAI_API_KEY', env)
        self.entry.pw_uid = 0
        with self.assertRaisesRegex(ValueError, '工作用户'):
            get()

    def test_link_requires_official_host_loopback_pkce_and_state(self):
        self.assertEqual(login.login_url(b'  ' + LINK.encode() + b'\x1b[0m'), LINK)
        for bad in (LINK.replace('https:', 'http:'), LINK.replace('.com/', '.com.example/'),
                    LINK.replace('1455', '3001'), LINK.replace('localhost', 'server.invalid'),
                    LINK.replace('S256', 'plain'), LINK.replace('&state=', '&other='),
                    LINK + '&state=again', LINK + '&redirect_uri=http://example.test'):
            self.assertIsNone(login.login_url(bad.encode()))

    def test_duplicate_login_and_existing_credentials_are_left_alone(self):
        path = self.root / 'lock'
        with patch.object(login.signal, 'signal'), patch.object(login, 'wait_for_login') as launch:
            with path.open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self.assertEqual(login.sign_in(None, path), 'busy')
            for state in ('signedIn', 'unknown', 'missing'):
                with patch.object(login, 'status', return_value=state):
                    self.assertEqual(login.sign_in(None, path), state)
            launch.assert_not_called()

    def exercise(self, body, *, signed_in=True, timeout=3, cancel=False):
        code = f"""
import os,sys,time
if sys.argv[-1]=='status':
    print('Logged in using ChatGPT' if {signed_in} else 'Not logged in', file=sys.stderr)
    sys.exit(0 if {signed_in} else 1)
print('sensitive CLI text',file=sys.stderr)
{body}
"""
        cmd = ([sys.executable, '-I', '-c', code, 'login'],
               dict(cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT, start_new_session=True))
        read, write = os.pipe()
        output = io.StringIO()
        with os.fdopen(read, 'rb') as end, os.fdopen(write, 'wb') as sender, contextlib.redirect_stdout(output):
            if cancel:
                sender.close()
            result = login.wait_for_login(cmd, end, timeout=timeout)
        self.assertNotIn('sensitive', output.getvalue())
        return result, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_only_a_fresh_login_status_confirms_success(self):
        for signed_in in (True, False):
            result, replies = self.exercise(f'print({LINK!r}, flush=True)', signed_in=signed_in)
            self.assertEqual(result, 'signedIn' if signed_in else 'unverified')
            self.assertEqual(replies, [dict(state='waiting', url=LINK)])

    def test_invalid_cli_link_is_not_relayed(self):
        self.assertEqual(self.exercise('print("https://untrusted.invalid/login")'), ('invalid', []))

    def test_eof_and_timeout_reap_an_unfinished_cli(self):
        self.assertEqual(self.exercise('time.sleep(60)', cancel=True), ('cancelled', []))
        self.assertEqual(self.exercise('time.sleep(60)', timeout=0.1), ('expired', []))

    def test_catalog_refresh_uses_only_the_local_capable_gateway(self):
        with (patch.object(agent, 'account', return_value={'username': 'fixture'}),
              patch.object(agent.pwd, 'getpwnam', return_value=self.entry),
              patch.object(agent, 'API_DIRECTORY', self.root),
              patch.object(agent, 'safe_code_api_admin', return_value={'scheduled': True}) as admin):
            request = {'action': 'codex_login_complete'}
            for rev in (107, 118, 119):
                (self.root/'server.py').write_text(f'GATEWAY_REVISION = {rev}\n')
                self.assertEqual(agent.safe_code_api(request), {'scheduled': rev == 119})
            admin.assert_called_once()
            self.assertEqual(admin.call_args.args[1], request)
            with self.assertRaisesRegex(RuntimeError, '远程网关'):
                agent.safe_code_api({**request, 'gateway_target': 'a'*32})

    def test_workspace_queries_do_not_require_request_files(self):
        with (patch.object(agent, 'require_ubuntu'), patch.object(agent, 'inspect', return_value={'hostname': 'fixture'}),
              patch.object(agent, 'codex_login_command', return_value=None), patch.object(agent, 'result') as reply,
              patch.object(agent.os, 'geteuid', return_value=0)):
            for flag, expected in (('--inspect', {'hostname':'fixture'}), ('--codex-login-status', 'missing')):
                with patch.object(sys, 'argv', ['agent.py', flag]):
                    agent.main()
                reply.assert_called_once_with(expected)
                reply.reset_mock()


if __name__ == '__main__':
    unittest.main()
