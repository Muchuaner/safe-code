"""Exercise manual VPS login with a fake native bridge. Never open an auth site."""
import json
import os
from pathlib import Path
from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = 'https://safe-code.local/'
FIXTURE = """
window.__safeCodeDesktop=true;
window.__safeCodeNativeDialogs=window.__safeCodePlatform==='macos';
window.__safeCodeAcceptance=true;
window.__safeCodeConnectionAcceptance=true;
window.loginState='missing';
window.link='https://auth.openai.com/oauth/authorize?fixture=manual-only&state=example';
window.calls=[];
window.pendingLogin={};
window.open=()=>{throw Error('automatic browser launch')};
window.chrome={webview:{postMessage({op,id,args}){
  calls.push({op,args});
  let result=null;
  if(op==='services.preferences')result={enabled:false,confirmed:true};
  if(op==='notice.state')result={accepted:true};
  if(op==='window.dialogs')queueMicrotask(()=>safeCodePresentNativeDialog(args.panels.at(-1)?.id||''));
  if(op==='connect')result={server:{osVersion:'24.04',hostname:'Test VPS',cloudReady:true,statuses:{account:true},assignedIps:[]}};
  if(op==='safeCodeApi.publicStatus')result={installed:false,enabled:false};
  if(op==='codexLogin.status')result=loginState;
  if(op==='codexLogin.start'){
    if(window.holdStart){window.startReply=()=>safeCodeNativeResponse({id,result:{state:'waiting',url:link}});return;}
    result=window.immediate ? {state:immediate} : {state:'waiting',url:link};
  }
  if(op==='codexLogin.wait'){
    pendingLogin[args.attempt]=state=>safeCodeNativeResponse({id,result:{state}});
    return;
  }
  if(op==='copy')result=true;
  if(op==='copy'&&window.noClipboard&&window.__safeCodePlatform==='macos')result=false;
  else if(op==='copy'&&window.noClipboard){
    queueMicrotask(()=>safeCodeNativeResponse({id,error:'clipboard unavailable'}));
    return;
  }
  queueMicrotask(()=>safeCodeNativeResponse({id,result}));
}}};
"""


def test(browser, platform):
    page = browser.new_page(viewport={'width': 788, 'height': 680}, reduced_motion='reduce')
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.on('popup', lambda _: errors.append('popup'))
    page.set_default_timeout(6000)

    def serve(route):
        if not route.request.url.startswith(ORIGIN):
            errors.append('outside request')
            return route.abort()
        file = ROOT / route.request.url.removeprefix(ORIGIN).split('?', 1)[0]
        if file.is_file():
            return route.fulfill(path=str(file))
        route.fulfill(status=404, body='')

    def capture(name):
        if directory := os.environ.get('SAFECODE_LOGIN_SCREENSHOTS'):
            page.screenshot(path=Path(directory) / f'{platform}-{name}.png', animations='disabled')

    page.route('**/*', serve)
    page.add_init_script('window.__safeCodePlatform=' + json.dumps(platform) + ';' + FIXTURE)
    page.goto(ORIGIN + 'web/index.html')
    page.wait_for_function('window.safeCodeNativeReady')
    page.locator('#ip').fill('192.0.2.42')
    page.locator('#username').fill('root')
    page.locator('#password').fill('fixture')
    page.locator('#connect').click()
    maintenance = page.locator('#maintenance-mode')
    maintenance.click()
    login = page.locator('#codex-login')
    badge = page.locator('#codex-login-state')
    dialog = page.locator('#codex-login-dialog')
    link = page.locator('#codex-login-url')
    copy = page.locator('#codex-login-copy')
    cancel = page.locator('#codex-login-cancel')
    message = page.locator('#codex-login-status')
    expect(page.locator('.ip-card + .codex-login-card + .group-title')).to_have_text('本机接入')
    expect(badge).to_have_text('未安装')
    expect(login).to_be_disabled()
    page.evaluate("loginState='signedOut'")
    maintenance.click()
    expect(badge).to_have_text('未登录')
    login.scroll_into_view_if_needed()
    capture('service')
    login.click()
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text('本机或 VPS')
    expect(dialog).to_contain_text('「Test VPS」上的 Codex CLI')
    if platform == 'macos':
        page.wait_for_function("document.querySelector('#codex-login-dialog.native-dialog-front')!==null")
        page.set_viewport_size({'width': 460, 'height': 360})
        expect(copy).to_be_in_viewport(ratio=1)
    expect(dialog.locator('a')).to_have_count(0)
    expect(link).to_have_value(page.evaluate('link'))
    assert link.evaluate('e=>e.readOnly')
    assert not page.evaluate("calls.some(x=>x.op==='copy'||x.op.endsWith('.open'))")
    capture('dialog')
    copy.click()
    expect(message).to_contain_text('链接已复制')
    assert page.evaluate("calls.filter(x=>x.op==='copy').length===1&&calls.find(x=>x.op==='copy').args.text===link")
    page.evaluate('window.noClipboard=true')
    copy.click()
    expect(message).to_contain_text('手动复制')
    assert link.evaluate('e=>e.selectionStart===0 && e.selectionEnd===e.value.length')
    first = page.evaluate('Object.keys(pendingLogin)[0]')
    if platform == 'macos':
        page.evaluate("safeCodeCloseNativeDialog('codex-login-dialog')")
        page.set_viewport_size({'width': 788, 'height': 680})
    else:
        page.keyboard.press('Escape')
    expect(link).to_have_value('')
    page.wait_for_function("calls.some(x=>x.op==='codexLogin.cancel')")
    assert page.evaluate("calls.find(x=>x.op==='codexLogin.cancel').args.attempt") == first
    expect(login).to_be_enabled()
    page.evaluate("window.holdStart=true")
    login.click()
    expect(copy).to_be_disabled()
    early = page.evaluate("calls.filter(x=>x.op==='codexLogin.start').at(-1).args.attempt")
    cancel.click()
    page.wait_for_function("id=>calls.some(x=>x.op==='codexLogin.cancel'&&x.args.attempt===id)", arg=early)
    page.evaluate('startReply()')
    page.wait_for_function("id=>calls.filter(x=>x.op==='codexLogin.cancel'&&x.args.attempt===id).length===2", arg=early)
    expect(link).to_have_value('')
    page.evaluate("window.holdStart=false; window.immediate='localBusy'")
    login.click()
    expect(message).to_contain_text('1455')
    expect(copy).to_be_hidden()
    cancel.click()
    page.evaluate('window.immediate=null')
    login.click()
    expect(copy).to_be_enabled()
    page.evaluate("first=>pendingLogin[first]('signedIn')", first)
    expect(message).to_contain_text('等待浏览器授权')
    page.evaluate("Object.values(pendingLogin).at(-1)('signedIn')")
    expect(badge).to_have_text('已登录')
    expect(message).to_contain_text('登录成功')
    expect(login).to_be_disabled()
    expect(link).to_have_value('')
    expect(copy).to_be_hidden()
    cancel.click()
    assert not page.evaluate("calls.some(x=>/open|safeCodeApi\\.manage|deploy/.test(x.op)&&!x.op.startsWith('deployment.settings'))")
    assert not errors, errors
    page.close()
    print(platform, 'manual copy, no auto-open, stale responses, cancellation and login verified')


if __name__ == '__main__':
    with sync_playwright() as p:
        path = os.getenv('SAFECODE_TEST_BROWSER', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
        with p.chromium.launch(executable_path=path) as browser:
            for platform in ('windows', 'macos'):
                test(browser, platform)
