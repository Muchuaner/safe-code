"""Update only the static assets of an existing, authenticated Safe Code dashboard."""
import contextlib
import ctypes
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile


SOURCES = {'gateway.html', 'gateway.css', 'gateway.js', 'gateway-status.js', 'gateway-charts.js',
           'multi-gateway.js', 'multi-gateway.css', 'user-errors.js'}
ASSETS = (SOURCES - {'user-errors.js'}) | {'browser-bridge.js'}
REVISION = re.compile(rb'<meta name="safecode-gateway-revision" content="(\d+)">')


DIGEST = re.compile(rb'<meta name="safecode-gateway-digest" content="([a-f0-9]{64})">')


def digest(hashes):
    return hashlib.sha256(b''.join(hashes[name] for name in sorted(ASSETS))).hexdigest().encode()


class DashboardError(RuntimeError):
    pass


def render(files, revision):
    # Preserve the web service's fixed asset allowlist. The desktop itself still
    # uses its native transport and connect-src 'none'.
    if set(files) != SOURCES or not all(files.values()):
        raise DashboardError('网关管理网页组件不完整，请重新获取安装包。')
    assets = files.copy()
    html = assets['gateway.html']
    replacements = {
        b'<head>': b'<head>\n  <meta name="safecode-gateway-revision" content="%d">' % revision,
        b"connect-src 'none'": b"connect-src 'self'",
        b'src="user-errors.js"': b'src="browser-bridge.js"',
    }
    if REVISION.search(html) or DIGEST.search(html) or any(html.count(part) != 1 for part in replacements):
        raise DashboardError('网关管理网页与当前客户端不兼容，请更新 Safe Code 后重试。')
    for part, replacement in replacements.items():
        html = html.replace(part, replacement)
    assets['gateway.html'] = html
    bridge = Path(__file__).with_name('browser-bridge.js').read_bytes()
    if b'/_admin/rpc' not in bridge or b'window.safeCodeNativeResponse' not in bridge:
        raise DashboardError('管理网页接入组件损坏，请重新安装 Safe Code。')
    assets['browser-bridge.js'] = assets.pop('user-errors.js') + b'\n' + bridge
    references = re.findall(rb'<(?:link|script)\b[^>]*?\s(?:src|href)="([^"]+)"', html)
    if set(references) != {name.encode() for name in ASSETS - {'gateway.html'}}:
        raise DashboardError('网关管理网页引用的脚本或样式与安装包不一致，请更新 Safe Code 后重试。')
    value = digest({name: hashlib.sha256(data).digest() for name, data in assets.items()})
    assets['gateway.html'] = html.replace(b'<head>', b'<head><meta name="safecode-gateway-digest" content="' + value + b'">')
    return assets


def checked(path, *, directory=False):
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise DashboardError('管理网页目录或文件的归属和权限异常，请检查后重试。')


def fingerprint(site):
    checked(site, directory=True)
    if {item.name for item in site.iterdir()} != ASSETS:
        raise DashboardError('管理网页含有自定义文件或缺少组件，请先核对网页目录再更新。')
    hashes = {}
    for name in ASSETS:
        path = site / name
        checked(path)
        if path.stat().st_size > 8 * 1024**2:
            raise DashboardError('管理网页文件大小异常，请检查网页目录。')
        hashes[name] = hashlib.sha256(path.read_bytes()).digest()
    return hashes


def exchange(left, right):
    # Linux renameat2(RENAME_EXCHANGE) keeps the live path available even on failure.
    swap = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
    if swap is None or swap(-100, os.fsencode(left), -100, os.fsencode(right), 2) != 0:
        raise DashboardError('管理网页目录切换失败，请检查文件系统是否支持原子交换及目录权限。')


def managed_snapshot(root, unit, user, managed_service, run):
    site = root / 'site'
    if root.resolve() != root:
        raise DashboardError('管理网页目录指向其他位置，请检查网页安装路径。')
    checked(root, directory=True)
    for path in (unit, root / 'admin_web.py', root / 'gate.py'):
        checked(path)
    managed_service(unit, '', user, '/usr/bin/python3 -B ' + str(root / 'admin_web.py'))
    if run(['systemctl', 'show', '-p', 'DropInPaths', '--value', unit.name], timeout=8).stdout.strip():
        raise DashboardError('检测到自定义管理网页服务配置，请核对配置后重试。')
    return fingerprint(site)

def outdated(root, unit, user, revision, managed_service, run):
    if not unit.is_file() or unit.is_symlink():
        return False
    # Check the lightweight on-disk marker first. Query systemd only for drift.
    if root.resolve() != root:
        return False
    checked(root, directory=True)
    site = root / 'site'
    hashes = fingerprint(site)
    html = (site / 'gateway.html').read_bytes()
    marker = REVISION.search(html)
    if marker and int(marker[1]) > revision:
        return False
    if marker and int(marker[1]) == revision and (seal := DIGEST.search(html)):
        hashes['gateway.html'] = hashlib.sha256(DIGEST.sub(b'', html, count=1)).digest()
        if digest(hashes) == seal[1]:
            return False
    if b'/_admin/rpc' not in (site / 'browser-bridge.js').read_bytes():
        return False
    managed_snapshot(root, unit, user, managed_service, run)
    return True


@contextlib.contextmanager
def prepare(root, unit, user, files, revision, managed_service, run):
    site = root / 'site'
    temp = None
    keep = False

    def setting(name):
        return run(['systemctl', 'show', '-p', name, '--value', unit.name], timeout=8).stdout.strip()

    def current():
        return managed_snapshot(root, unit, user, managed_service, run)

    def verify():
        if fingerprint(site) != expected:
            raise DashboardError('管理网页文件校验失败，请检查网页目录后重试。')
        # A service with a private mount namespace could still see old assets.
        # Leave stopped services stopped. Never change their unit or credentials.
        pid = setting('MainPID')
        if pid == '0':
            return
        if not pid.isdecimal() or int(pid) <= 1 or fingerprint(
                Path('/proc') / pid / 'root' / site.relative_to('/')) != expected:
            raise DashboardError('网页服务仍在读取旧文件，请检查服务的目录挂载后重试。')

    def publish():
        nonlocal keep
        swapped = False
        try:
            if current() != previous or fingerprint(stage) != expected:
                raise DashboardError('更新期间管理网页文件发生变化，请核对后重试。')
            if previous != expected:
                exchange(site, stage)
                swapped = True
            verify()
        except Exception as error:
            if swapped:
                try:
                    exchange(site, stage)
                except DashboardError:
                    keep = True
                    raise DashboardError(f'管理网页回退未完成，原网页保留在 {stage}，请检查并恢复。') from error
            if isinstance(error, DashboardError):
                raise
            raise DashboardError('同步管理网页失败，请检查网页服务和目录权限后重试。') from error

    try:
        try:
            previous = current()
            marker = REVISION.search((site / 'gateway.html').read_bytes())
            if marker and int(marker[1]) > revision:
                raise DashboardError('已部署的管理网页版本更高，请更新客户端后重试。')
            if b'/_admin/rpc' not in (site / 'browser-bridge.js').read_bytes():
                raise DashboardError('无法确认现有管理网页的接入方式，请先检查网页服务。')
            assets = render(files, revision)
            expected = {name: hashlib.sha256(data).digest() for name, data in assets.items()}
            temp = Path(tempfile.mkdtemp(prefix='.gateway-web-', dir=root))
            stage = temp / 'site'
            stage.mkdir()
            stage.chmod(0o755)
            for name, data in assets.items():
                (stage / name).write_bytes(data)
                (stage / name).chmod(0o644)
            if fingerprint(stage) != expected:
                raise DashboardError('管理网页写入校验失败，请检查存储空间后重试。')
        except DashboardError:
            raise
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
            raise DashboardError('准备管理网页失败，请检查网页服务、目录权限和剩余空间后重试。') from error
        yield publish
    finally:
        if temp is not None and not keep:
            shutil.rmtree(temp, ignore_errors=True)
