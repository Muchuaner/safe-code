"""Exercise both desktop login bridges and the offline web preview with no key files or network."""
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'https://safe-code.local/'
LOGIN = ORIGIN + 'web/index.html'
SMALL = {'width': 360, 'height': 536}
TARGET = {'host': '192.0.2.18', 'username': 'dev', 'port': 2222}
PHRASE = ' fixture-secret with spaces '

BRIDGE = """
window.__safeCodeDesktop = true;
window.__safeCodeNativeDialogs = window.__safeCodePlatform === 'macos';
window.calls = [];
const scenario = location.search.slice(1);
let locked = scenario === 'unlock';
const profile = {host:'192.0.2.18', username:'dev', port:2222, usesPrivateKey:true,
                 needsPassphrase:scenario !== 'resume'};
const saved = {...profile, savedProfile:true};
window.chrome = {webview:{postMessage({id,op,args}){
  calls.push({op,args:structuredClone(args)});
  let result = null, error;
  switch(op){
    case 'notice.state': result={accepted:true}; break;
    case 'window.dialogs': safeCodePresentNativeDialog(args.panels.at(-1)?.id); break;
    case 'services.preferences': case 'services.confirm': result={confirmed:true}; break;
    case 'desktopKey.status': result={configured:false}; break;
    case 'login.servers': result=[profile]; break;
    case 'login.restoreAvailable': result=locked; break;
    case 'login.restoreSaved': locked=false; result=saved; break;
    case 'login.load': case 'gateways.resume-settings':
      result=scenario && !locked ? saved : null; break;
    case 'ssh.pickKey':
      if(!window.cancelPicker)result=window.replacement||{keyId:'fixture-handle',name:'fixture-key.pem'}; break;
    case 'connection.info': result={host:profile.host,username:profile.username,port:profile.port}; break;
    case 'connection.reauthenticate':
      if(args.passphrase==='fixture-secret-wrong')error='SSH 私钥认证失败';
      else result={ready:true,mount:{count:1,state:'connected',message:'connected'}};
      break;
    case 'host.trust': window.challenge=false; break;
    case 'connect':
      if(window.challenge) {
        result={requiresTrust:true,token:'trust-once',
                key:{host:args.host,port:args.port,fingerprint:'SHA256:fixture'}};
      } else {
        result={ready:true,usesPrivateKey:!!(args.keyId||args.savedProfile),
                server:{hostname:'fixture',osId:'ubuntu',statuses:{},assignedIps:[]}};
      }
      break;
  }
  queueMicrotask(()=>safeCodeNativeResponse({id,result,error}));
}}};
"""


def connections(page):
    return page.evaluate("calls.filter(c=>c.op==='connect').map(c=>c.args)")


def change_port(page, port):
    page.locator('#advanced-connect').click()
    page.locator('#ssh-port').fill(str(port))
    page.locator('#advanced-form [type=submit]').click()
    expect(page.locator('#advanced-dialog')).to_be_hidden()


def check_connected(page, key=True):
    expect(page.locator('#workspace-screen')).to_have_attribute('data-phase', 'ready')
    expect(page.locator('#ssh-passphrase')).to_have_value('')
    assert page.locator('#update-login-password').is_hidden() == key
    assert page.locator('#update-login-key').is_visible() == key
    # A key handle or passphrase must never appear in other RPCs, diagnostics or browser storage.
    assert page.evaluate("""() => !/fixture-handle|fixture-key[.]pem|replacement[.]pem|fixture-secret/.test(JSON.stringify([
        calls.filter(c=>!['connect','connection.reauthenticate'].includes(c.op)),
        localStorage, sessionStorage, document.cookie
    ]))""")


def check_manual(page):
    page.goto(LOGIN)
    page.locator('#ip').fill(TARGET['host'])
    page.locator('#username').fill(TARGET['username'])
    page.locator('#ssh-auth-key').click()
    page.locator('#ssh-key-pick').click()
    page.locator('#connect').click()
    check_connected(page)
    assert connections(page) == [dict(TARGET, port=22, keyId='fixture-handle', passphrase='', automatic=False)]

    page.goto(LOGIN)
    page.locator('#ip').fill(TARGET['host'])
    page.locator('#username').fill(TARGET['username'])
    page.locator('#password').fill('fixture-password')
    page.locator('#ssh-auth-key').click()
    expect(page.locator('#password')).to_have_value('')
    expect(page.locator('#ssh-passphrase')).to_have_attribute('type', 'password')
    page.evaluate('window.cancelPicker=true')
    page.locator('#ssh-key-pick').click()
    page.locator('#connect').click()
    expect(page.locator('#connection-message')).not_to_be_empty()
    assert not connections(page)
    page.evaluate('window.cancelPicker=false;window.challenge=true')
    page.locator('#ssh-key-pick').click()
    expect(page.locator('#ssh-key-pick')).to_contain_text('fixture-key.pem')
    change_port(page, TARGET['port'])
    page.locator('#ssh-passphrase').fill(PHRASE)
    for selector in ['#ssh-key-pick', '#ssh-passphrase', '#connect', '#advanced-connect', '#back']:
        expect(page.locator(selector)).to_be_in_viewport(ratio=1)
    page.locator('#connect').click()
    expect(page.locator('#app-message-detail-text')).to_contain_text('192.0.2.18:2222')
    page.locator('#app-message-confirm').click()
    check_connected(page)
    assert page.evaluate("calls.filter(c=>c.op==='host.trust').map(c=>c.args)") == [{'token': 'trust-once'}]
    assert connections(page) == [dict(TARGET, keyId='fixture-handle', passphrase=PHRASE, automatic=False)] * 2


def check_password_and_switch(page):
    page.goto(LOGIN)
    page.locator('#ip').fill(TARGET['host'])
    page.locator('#username').fill(TARGET['username'])
    page.locator('#ssh-auth-key').click()
    page.locator('#ssh-key-pick').click()
    page.locator('#ssh-passphrase').fill(PHRASE)
    page.locator('#ssh-auth-password').click()
    expect(page.locator('#ssh-passphrase')).to_have_value('')
    page.locator('#password').fill('fixture-password')
    page.locator('#connect').click()
    check_connected(page, key=False)
    assert connections(page) == [dict(TARGET, port=22, password='fixture-password', automatic=False)]
    page.set_viewport_size({'width': 900, 'height': 740})
    page.locator('#switch-server').click()
    page.locator('.server-option').filter(has_text='SSH 2222').click()
    expect(page.locator('#ssh-passphrase')).to_be_visible()
    assert len(connections(page)) == 1
    page.locator('#ssh-passphrase').fill(PHRASE)
    page.locator('#connect').click()
    check_connected(page)
    assert connections(page)[1:] == [dict(TARGET, savedProfile=True, passphrase=PHRASE, automatic=False)]


def check_rotation(page):
    page.evaluate("""() => {
        window.rotationStart=calls.length;
        window.replacement={keyId:'fixture-handle-new',name:'replacement.pem'};
        safeCodeMountStatus({count:1,state:'attention',authenticationRequired:true,message:'SSH 认证失败'});
    }""")
    page.locator('#update-login-key').click()
    expect(page.locator('#credential-password')).to_be_hidden()
    passphrase = page.locator('#credential-passphrase')
    expect(passphrase).to_have_attribute('type', 'password')
    picker = page.locator('#credential-key-pick')
    submit = page.locator('#credential-form [type=submit]')
    picker.click()
    expect(picker).to_contain_text('replacement.pem')
    passphrase.fill('fixture-secret-wrong')
    submit.click()
    expect(page.locator('#credential-error')).to_contain_text('认证失败')
    expect(passphrase).to_have_value('')
    expect(page.locator('#mount-guard-status')).to_contain_text('需要处理')
    expect(picker).to_contain_text('replacement.pem')
    passphrase.fill(PHRASE)
    submit.click()
    expect(page.locator('#credential-dialog')).to_be_hidden()
    expect(passphrase).to_have_value('')
    expect(picker).not_to_contain_text('replacement.pem')
    expect(page.locator('#mount-guard-status')).to_contain_text('挂载 1 个目录 · 守护中')
    page.locator('#app-message-confirm').click()
    check_connected(page)
    attempts = page.evaluate("""calls.slice(rotationStart)
        .filter(c=>['connect','connection.disconnect','connection.reauthenticate','mount.apply'].includes(c.op))""")
    assert attempts == [{'op': 'connection.reauthenticate', 'args': {'keyId': 'fixture-handle-new', 'passphrase': value}}
                        for value in ('fixture-secret-wrong', PHRASE)]


def check_saved(page, platform):
    page.set_viewport_size(SMALL)
    page.goto(LOGIN + ('?unlock' if platform == 'macos' else '?encrypted'))
    if platform == 'macos':
        page.locator('#restore-saved-login').click()
    expect(page.locator('#ssh-auth-key')).to_have_attribute('aria-pressed', 'true')
    expect(page.locator('#ip')).to_have_value(TARGET['host'])
    expect(page.locator('#ssh-passphrase')).to_have_value('')
    page.locator('#connect').click()
    assert not connections(page)
    # Changing only the port must invalidate the saved credential.
    change_port(page, 65535)
    page.locator('#ssh-passphrase').fill(PHRASE)
    page.locator('#connect').click()
    expect(page.locator('#connection-message')).not_to_be_empty()
    assert not connections(page)
    page.locator('#ssh-key-pick').click()
    expect(page.locator('#ssh-passphrase')).to_have_value('')
    page.locator('#connect').click()
    check_connected(page)
    request, = connections(page)
    assert request.pop('passphrase', '') == ''
    assert request == dict(TARGET, port=65535, keyId='fixture-handle', automatic=False)
    page.goto(LOGIN + '?resume')
    check_connected(page)
    assert connections(page) == [dict(TARGET, savedProfile=True, automatic=True)]


def check_preview(page):
    page.goto(LOGIN)
    page.locator('#accept').click()
    page.locator('#ip').fill(TARGET['host'])
    page.locator('#username').fill(TARGET['username'])
    page.locator('#ssh-auth-key').click()
    expect(page.locator('#ssh-key-preview')).to_be_visible()
    expect(page.locator('#ssh-key-pick')).to_be_hidden()
    expect(page.locator('#ssh-passphrase')).to_be_hidden()
    expect(page.locator('#login-form input[type=file]')).to_have_count(0)
    expect(page.locator('#connect')).to_be_disabled()


def main():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        errors = []

        def assets(route):
            url = route.request.url
            if not url.startswith(ORIGIN) or route.request.method != 'GET':
                errors.append('Unexpected network request')
                route.abort()
                return
            path = ROOT / url[len(ORIGIN):].split('?', 1)[0]
            if path.is_file():
                route.fulfill(path=str(path))
            else:
                route.fulfill(status=404, body='')

        for platform in ('windows', 'macos', 'preview'):
            page = browser.new_page(viewport=SMALL, reduced_motion='reduce')
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.route('**/*', assets)
            if platform == 'preview':
                check_preview(page)
            else:
                page.add_init_script(f"window.__safeCodePlatform='{platform}';" + BRIDGE)
                check_manual(page)
                check_password_and_switch(page)
                check_rotation(page)
                check_saved(page, platform)
            page.close()
            assert not errors, errors
            print(f'SSH key login UI passed ({platform})')
        browser.close()


if __name__ == '__main__':
    main()
