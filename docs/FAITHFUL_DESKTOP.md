# 忠实代理（Faithful Desktop Proxy）

## 目标

让 Claude Desktop 的第三方网关模式尽可能还原原版体验：Desktop 继续持有自己的系统提示、客户端工具定义、完整历史与编排权，网关只负责模型推理与协议转发。对标 magpie 的网关设计——原版 Desktop 的功能（Code/Cowork 工具循环、附件、流式、思考块等）由 Desktop 自己执行，网关不接管它们。

与 CloudCLI 任务转发模式（见 [CLOUDCLI_GATEWAY.md](CLOUDCLI_GATEWAY.md)）的区别：

| | CloudCLI 模式 | 忠实代理模式 |
| --- | --- | --- |
| 编排权 | 远端 CloudCLI/Claude Code | Desktop 客户端 |
| 系统提示/工具/历史 | 不转发，远端自建 | 原样透传 |
| 工具执行 | VPS 项目目录内 | Desktop 本机，网关只停放并回填结果 |
| `count_tokens` | 404 | 本地估算返回 |
| 流式 | CloudCLI 事件转译 | CLI 原生 Anthropic 流事件直转 |
| 附件/计划/审批 | 依赖 CloudCLI 网页授权 | Desktop 原生处理，无网页授权依赖 |

## 启用

网关 `config.json` 增加：

```json
{ "desktop_backend": "faithful" }
```

- 回环桥接（`desktop_gateway.py --serve`）：设置后不再要求 CloudCLI 配置。
- 公网网关（`server.py`）：仍按现有流程安装和签发 Key；`desktop_backend` 随配置传入 per-key Manager。CloudCLI 相关管理接口（历史同步等）在 CloudCLI 已配置时保持可用。
- 未设置该键时行为完全不变（CloudCLI 模式或旧直启分支）。

### 两种后端共存与每 Key 选择

公网网关上两种后端可同时服务不同 Key：密钥管理（创建/编辑密钥）新增「对话后端」选项——跟随网关默认 / CloudCLI 任务转发 / 忠实代理。选择随 Key 保存（`keys.backend`），构造该 Key 的会话管理器时覆盖网关默认；编辑后端后已缓存的会话管理器会重建，新对话生效。未选择（null）的 Key 跟随网关 `desktop_backend` 默认。回环桥接（单用户）仍用网关级配置键。旧网关未报告 `backend_selection_supported` 时客户端隐藏该选项。

## 请求链路

```
Claude Desktop ──Messages──▶ SafeCode 本机转发 ──HTTPS──▶ server.py
  ──▶ desktop_gateway Handler ──▶ FaithfulBackend.run
      ├─ 探测/起名/建议请求：本地应答（复用原有判定函数）
      ├─ 新任务：spawn claude CLI（每轮一个进程）
      │    -p --input-format stream-json --output-format stream-json
      │    --verbose --include-partial-messages --permission-mode dontAsk
      │    --tools '' --strict-mcp-config --permission-prompts none
      │    --append-system-prompt <Desktop 系统提示>（默认；faithfulSystemPrompt=replace 且 CLI 支持时改用 --system-prompt）
      │    --allowedTools mcp__desktop --mcp-config <desktop_tool_bridge.py>
      │    [--resume <会话>] [--effort <档位>] [--model <ID>]
      ├─ 工具调用：CLI 经 MCP 桥接调用 Desktop 工具
      │    网关按 _meta["claudecode/toolUseId"] 停放（旧版 CLI 按名称+参数匹配）
      │    本轮以 stop_reason=tool_use 结束，进程保持存活
      └─ 下一请求携带 tool_result：网关回填到停放的 MCP 调用，CLI 继续输出
```

- 系统提示、工具定义、消息历史（含图片/文档块）原样进入 CLI；仅对新增任务文本应用网关前置审查（`review_prompt`），与 CloudCLI 模式一致。
- 流式响应直接转发 CLI 的原生 `message_start / content_block_* / message_delta / message_stop` 事件，仅把 `mcp__desktop__<名称>` 还原为 Desktop 工具名、把模型 ID 还原为请求值。
- 会话续接使用 CLI 的 `--resume`；历史编辑/重试沿用 `DesktopHistory` 检查点与请求指纹。
- `count_tokens` 为本地估算（CJK 约 1 token/字，其余约 4 字符/token，图片按 1600 计），仅用于上下文用量显示。

## 安全边界

- CLI 原生工具全部禁用（`--tools ''`），唯一可用工具是经 MCP 桥接的 Desktop 客户端工具；工具是否执行由 Desktop 自己的审批界面决定，VPS 不执行客户端工具。
- 桥接进程只连接网关本机 socket（生产为 Unix socket），按一次性 turn token 绑定；不持有凭据。
- 进程环境剥离 `SSH_*`/`SUDO_*`；停放超过 30 分钟或空闲超时的会话被清理。
- 并发槽位默认 2（`faithfulSlots` 可配），公网层的 Key 限额、余额、排队与用量统计照常生效。
- 中途余额熔断：忠实轮次每 2 秒检查余额（live meter 或 `requires_budget_abort`），耗尽即 402 中止本轮，与旧链路语义对齐。
- 实时用量：忠实轮次挂 RealtimeUsage meter，按 CLI 会话 UUID 直接绑定 transcript（`bind_native`，不依赖 CloudCLI auth.db），订阅窗口实时读数与旧链路一致。
- 系统提示默认 `--append-system-prompt`（保留 CLI 原生身份提示，降低上游指纹风险）；`faithfulSystemPrompt: "replace"` 可显式切换为整体替换以追求最大还原度。

## 已知限制（v1）

- 网关默认后端已有客户端 UI 开关（「默认后端」对话框，`set_desktop_backend`），保存后重启网关生效；每 Key 选择见密钥管理「对话后端」。
- 服务端闸1（会话构造）/闸2（设备配对）/闸3 的 `enable_public` 均已拆除 CloudCLI 前置：干净 VPS 只要网关默认 `desktop_backend: "faithful"`，即可不装 CloudCLI 手动配置公网、签发 Key、设备配对与启用。每 Key 选 faithful 同样不需要 CloudCLI；选 cloudcli 的 Key 仍要求 CloudCLI 配置在场（否则 503）。干净 VPS 上若网关默认不是 faithful，公网仍不可用。客户端 `cloud.open`/`cloud.expose`/`cloud.login` 仍正确要求 CloudCLI（它们是 CloudCLI 专属功能）。
- `tool_choice` 强制指定工具、自定义采样参数与停止序列仍按原桥接约束拒绝。
- 模型白名单（`allowed_models`）面向 CloudCLI 模型 ID/自动选项（default/best 等），与忠实代理的原生 claude 目录 ID 可能不匹配：受限 Key＋忠实代理时请用原生 claude ID 或不设白名单；自动选项到原生目录的映射为后续工作。
- CLI 不支持完全关闭思考模式的单次请求语义（沿用原约束）。
- 需要 Linux 实机验证真实 Claude Code 的 `--append-system-prompt`/`--system-prompt`、`_meta` toolUseId 与流式行为；当前自动化测试使用仿真 CLI 覆盖协议链路。旧 CloudCLI 回归套件依赖 Linux（geteuid/pwd/websocket），本机 Windows 与未启动的 Docker 无法运行，待 Linux/CI 补跑。

## 测试

```sh
python3 tools/test_faithful_desktop.py
```

仿真 claude 通过真实的 `desktop_tool_bridge.py` 连接网关 socket，覆盖：文本往返与 `--resume`、工具跨请求停放/回填（含无 `_meta` 回退匹配）、过期/占用冲突、失败映射、本地探测/起名、`count_tokens`、HTTP 流式与停止。Windows 可运行（测试内提供 fcntl 桩与回环 TCP 桥接回退）；生产路径为 Linux Unix socket。