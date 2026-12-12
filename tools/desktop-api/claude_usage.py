"""Read Claude subscription windows through the CloudCLI plugin."""

from datetime import datetime
import os
import time


PLUGIN_WINDOWS = {'session': 'five_hour', 'weekly_all': 'seven_day'}
PLUGIN_SOURCE = 'cloudcli_plugin'
NON_SUBSCRIPTION_ENV = (
    'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL',
    'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY',
)


class PluginUsageUnavailable(ValueError):
    def __init__(self, code, message, keep_previous=False):
        super().__init__(message)
        self.code = code
        self.keep_previous = keep_previous


def plugin_subscription(web_request):
    # Use the authenticated CloudCLI loopback proxy. Keep Claude credentials and
    # transcript access inside the plugin's own process.
    from desktop_gateway import CloudCliError, CloudCliWebAuthorizationError

    if any(os.environ.get(name) for name in NON_SUBSCRIPTION_ENV):
        raise PluginUsageUnavailable('claude_usage_api_auth', '当前 Claude Code 使用 API 或第三方认证，无法查询订阅额度。')
    try:
        registry = web_request('GET', '/api/plugins', timeout=4)
        plugins = registry.get('plugins') if isinstance(registry, dict) else None
        if not isinstance(plugins, list):
            raise PluginUsageUnavailable('claude_usage_unavailable', 'CloudCLI 未返回插件列表，请检查 CloudCLI 版本。')
        plugin = next((p for p in plugins if isinstance(p, dict) and p.get('name') == 'claude-usage'), None)
        if plugin is None:
            raise PluginUsageUnavailable('claude_usage_plugin_missing', '请在 CloudCLI 中安装 Claude Usage 插件。')
        if plugin.get('enabled') is False:
            raise PluginUsageUnavailable('claude_usage_plugin_disabled', '请在 CloudCLI 中启用 Claude Usage 插件。')
        try:
            value = web_request('GET', '/api/plugins/claude-usage/rpc/live', timeout=12, response_limit=65536)
        except CloudCliWebAuthorizationError:
            # CloudCLI just accepted the same web identity for the registry.
            # The proxy also passes the plugin's subscription-credential 401 through.
            raise PluginUsageUnavailable('claude_usage_claude_authorization', 'Claude Usage 无法验证订阅授权，请在 VPS 的 Claude Code 中重新登录后刷新。') from None
    except CloudCliWebAuthorizationError:
        raise PluginUsageUnavailable('claude_usage_web_authorization', '请在网关设置中重新授权 CloudCLI 网页账户，再查询 Claude 用量。') from None
    except CloudCliError as error:
        if error.status == 429:
            raise PluginUsageUnavailable('claude_usage_rate_limited', 'Claude 用量查询暂时受限，请稍后刷新。', keep_previous=True) from None
        raise PluginUsageUnavailable('claude_usage_unavailable', 'Claude Usage 插件暂未返回额度，请确认 Claude Code 已登录订阅账户后重试。', keep_previous=True) from None

    if not isinstance(value, dict):
        raise PluginUsageUnavailable('claude_usage_invalid_sample', 'Claude Usage 插件返回的额度格式不兼容，请更新插件。')
    if value.get('notice') and not value.get('limits'):
        raise PluginUsageUnavailable('claude_usage_login_unsupported', '当前 Claude Code 登录方式无法通过插件查询额度，请确认已登录 Claude 订阅账户。')
    fetched_at = value.get('fetchedAt')
    limits = value.get('limits')
    if type(fetched_at) is not int or not 0 < fetched_at <= (time.time() + 60) * 1000 or not isinstance(limits, list):
        raise PluginUsageUnavailable('claude_usage_invalid_sample', 'Claude Usage 插件返回的额度格式不兼容，请更新插件。')
    windows = {}
    for limit in limits:
        if not isinstance(limit, dict) or not isinstance(limit.get('kind'), str):
            continue
        name = PLUGIN_WINDOWS.get(limit['kind'])
        used = limit.get('percent')
        if name is None or name in windows or type(used) not in (int, float) or not 0 <= used <= 100:
            continue
        window = {'used': used}
        reset = limit.get('resetsAt')
        if isinstance(reset, str):
            try:
                parsed = datetime.fromisoformat(reset[:-1] + '+00:00' if reset.endswith('Z') else reset)
                if parsed.tzinfo is not None:
                    window['resets_at'] = int(parsed.timestamp())
            except (ValueError, OverflowError, OSError):
                pass
        windows[name] = window
    if not windows:
        raise PluginUsageUnavailable('claude_usage_no_windows', 'Claude Usage 插件未返回订阅额度，请确认 Claude Code 已登录订阅账户。')
    stale = value.get('stale') is True
    result = {'state': 'stale' if stale else 'available', 'source': PLUGIN_SOURCE,
              'windows': windows, 'sampled_at': fetched_at // 1000}
    if stale:
        result['reason'] = 'Claude Usage 暂未刷新，正在显示上次查询的额度。'
    return result


def codex_subscription(web_request):
    """Read only the account's Codex plan, never activity, credentials or other buckets."""
    from desktop_gateway import CloudCliError, CloudCliWebAuthorizationError
    try:
        registry = web_request('GET', '/api/plugins', timeout=4)
        plugins = registry.get('plugins') if isinstance(registry, dict) else None
        plugin = next((p for p in plugins if isinstance(p, dict) and p.get('name') == 'codex-usage'),
                      None) if isinstance(plugins, list) else None
        if not plugin or plugin.get('enabled') is False:
            raise PluginUsageUnavailable('codex_usage_plugin_missing', '请在 CloudCLI 中安装并启用 Codex Usage 插件。')
        data = web_request('GET', '/api/plugins/codex-usage/rpc/rate-limits', timeout=10, response_limit=65536)
    except CloudCliWebAuthorizationError:
        raise PluginUsageUnavailable('codex_usage_authorization', '请检查 CloudCLI 网页授权和 Codex 登录状态后重试。') from None
    except CloudCliError as error:
        if error.status == 429:
            raise PluginUsageUnavailable('codex_usage_rate_limited', 'Codex 用量查询暂时受限，请稍后刷新。', True) from None
        raise PluginUsageUnavailable('codex_usage_unavailable', 'Codex Usage 暂时无法读取额度，请检查 Codex 登录后重试。', True) from None
    limits = data.get('limits') if isinstance(data, dict) else None
    windows = {}
    now = int(time.time())
    for limit in limits if isinstance(limits, list) else ():
        if not isinstance(limit, dict) or limit.get('id') != 'codex' or not isinstance(limit.get('windows'), list):
            continue
        for row in limit['windows']:
            if not isinstance(row, dict):
                continue
            minutes, used = row.get('windowDurationMins'), row.get('usedPercent')
            if minutes not in (300, 10080) or type(used) not in (float, int) or not 0 <= used <= 100:
                continue
            value = {'used': used}
            if row.get('resetsAt') is not None:
                try:
                    stamp = datetime.fromisoformat(row['resetsAt'].replace('Z', '+00:00'))
                    if stamp.tzinfo is None or stamp.timestamp() <= now:
                        continue
                    value['resets_at'] = int(stamp.timestamp())
                except (AttributeError, ValueError, TypeError, OverflowError, OSError):
                    continue
            windows['five_hour' if minutes == 300 else 'seven_day'] = value
    if not windows:
        raise PluginUsageUnavailable('codex_usage_no_windows', 'Codex Usage 未返回有效额度，请确认订阅状态后刷新。')
    return {'state': 'available', 'source': PLUGIN_SOURCE, 'windows': windows, 'sampled_at': now}
