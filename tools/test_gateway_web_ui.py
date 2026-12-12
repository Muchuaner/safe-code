"""A public dashboard tab follows an upgrade only after its editor closes."""
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src/SafeCode.Core/Remote'))
import gateway_web


def check(browser):
    files = {name: (ROOT / 'web' / name).read_bytes() for name in gateway_web.SOURCES}
    assets = gateway_web.render(files, 118)
    revision = 118
    errors, navigations, checks = [], [], []

    def respond(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc == 'dashboard.invalid':
            if url.path == '/_admin/rpc' and req.method == 'POST':
                action = req.post_data_json['action']
                if action == 'list':
                    return route.fulfill(json={'value': {'gatewayRevision': revision, 'keys': [],
                                                         'waiting': 0, 'active_count': 0}})
                if action == 'refresh_subscription':
                    return route.fulfill(json={'value': {'state': 'unavailable'}})
            if url.path == '/':
                (navigations if req.is_navigation_request() else checks).append(revision)
                return route.fulfill(content_type='text/html', body=assets['gateway.html'])
            if url.path[1:] in assets:
                mime = 'text/javascript' if url.path.endswith('.js') else 'text/css'
                return route.fulfill(content_type=mime, body=assets[url.path[1:]])
        errors.append(req.url)
        route.abort()

    page = browser.new_page()
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.route('**/*', respond)
    page.goto('https://dashboard.invalid/')
    expect(page.locator('#gateway-version')).to_have_text('网关版本 rev118')
    assert not checks
    # A new backend may be up before the validated directory is exchanged.
    revision = 119
    page.locator('#refresh').click()
    expect(page.locator('#gateway-version')).to_have_text('网关版本 rev119')
    page.wait_for_function('!checkingDashboard')
    assert checks == [119] and navigations == [118]
    page.locator('#create-key').click()
    page.locator('#note').fill('尚未保存')
    assets = gateway_web.render(files, revision)
    # A response that arrives while a dialog is open must not discard its contents.
    page.evaluate("rpc('safeCodeApi.manage', {action:'list'})")
    expect(page.locator('#note')).to_have_value('尚未保存')
    assert checks == [119] and navigations == [118]
    page.keyboard.press('Escape')
    marker = page.locator('meta[name="safecode-gateway-revision"]')
    expect(marker).to_have_attribute('content', '119', timeout=6500)
    expect(page.locator('#gateway-version')).to_have_text('网关版本 rev119')
    page.locator('#refresh').click()
    expect(page.locator('#refresh')).to_be_enabled()
    assert navigations == [118, 119] and checks == [119, 119]
    assert not errors, errors
    page.close()


if __name__ == '__main__':
    with sync_playwright() as playwright:
        executable = os.environ.get('SAFECODE_TEST_BROWSER', '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
        with playwright.chromium.launch(executable_path=executable) as browser:
            check(browser)
            print('GATEWAY_WEB_WAIT_FOR_MATCHING_HTML_AND_IDLE_RELOAD_OK')
