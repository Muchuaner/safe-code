'use strict';
// The public service reads the site directory on every request. Only reload a
// stale tab once the matching HTML is live and the user has finished editing.
let checkingDashboard = false;
async function checkDashboardRevision(revision) {
  const current = document.querySelector('meta[name="safecode-gateway-revision"]')?.content;
  const idle = () => !document.hidden && !document.querySelector('dialog[open]') && !dashboard.busy;
  if (!current || !Number.isSafeInteger(revision) || String(revision) === current ||
      checkingDashboard || !idle()) return;
  checkingDashboard = true;
  try {
    const response = await fetch('/', {cache: 'no-store', redirect: 'error'});
    const marker = '<meta name="safecode-gateway-revision" content="' + revision + '">';
    if (response.ok && (await response.text()).includes(marker) && idle()) location.reload();
  } catch {
    // A promotion may still be in progress. The next successful list retries.
  } finally {
    checkingDashboard = false;
  }
}

window.chrome ??= {};
window.chrome.webview = {
  async postMessage({id, op, args}) {
    try {
      let result;
      if (op === 'copy') {
        await navigator.clipboard.writeText(args.text);
      } else if (op === 'safeCodeApi.manage' && (args.action.startsWith('multi.') || args.gateway_target)) {
        throw new Error('此网页只管理当前网关。请从 Safe Code 客户端管理其他网关。');
      } else if (op === 'safeCodeApi.manage') {
        const response = await fetch('/_admin/rpc', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(args),
          cache: 'no-store',
        });
        if (response.status === 401) {
          location.assign('/_gate/login');
          return;
        }
        const value = await response.json();
        if (value.error) throw new Error(value.error);
        if (!response.ok) throw new Error('网关管理请求失败。');
        result = value.value;
        if (args.action === 'list') void checkDashboardRevision(result?.gatewayRevision);
      } else {
        throw new Error('此网页操作不可用。');
      }
      window.safeCodeNativeResponse({id, result});
    } catch (error) {
      window.safeCodeNativeResponse({id, error: userErrorText(error, '网关管理请求失败。请刷新页面后重试。')});
    }
  },
};
