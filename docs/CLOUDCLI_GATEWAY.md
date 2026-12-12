# Claude Desktop 经 CloudCLI 访问 Mac

## 网关架构约束

API Key 请求统一经过 **SafeCode 网关 → CloudCLI**。CloudCLI 默认启动 Claude Code，允许 GPT 的普通 Key 和开发者 Key 均可选择 Codex。CloudCLI 使用独立发布的上游版本，网关安全改动由 SafeCode 的请求处理、设备授权和部署配置实现。CloudCLI 不可用时，网关直接返回错误。

### 可选的 Codex 接入

从 rev120 起，完成 CloudCLI 网页账户配置和 Codex 登录后，网关按 CloudCLI 与 Codex 账户可见模型的交集，将 GPT 以 `safecode-codex-gpt-*` 的名称列入模型管理。「全部模型」包含可用的 GPT，指定范围的 Key 只能使用勾选的模型，包括对应的 Ultra 档。升级前若有仅供 Claude 使用的 Key，请先限制模型范围。原有指定列表保持不变。开发者模式、历史同步、项目绑定和跳过附加提示词仍单独控制。旧版独占绑定不再决定 GPT 权限。

桌面端通过 `desktop_model_id` 使用 `safecode-claude-desktop/<版本及变体>` 路由，菜单显示 GPT 的原名。网关将路由还原为 Codex 模型 ID 后再检查权限和记录用量。此适配依赖桌面端的网关兼容行为，更新后应复核实际菜单。

从 rev122 起，网关按 [OpenAI API 官方标准价](https://developers.openai.com/api/docs/pricing?latest-pricing-expanded=true)估算 GPT 用量，纳入 Key 累计费用和余额。普通档和 Ultra 共用同一模型价格。这里的费用用于网关额度管理，实际订阅或 API 账单以服务商为准。

网关按 Codex 记录区分普通输入、缓存读取、缓存写入和输出，推理 Token 已包含在输出中。缓存写入缺少时长时按 30 分钟估算。对支持长上下文加价的已定价 GPT，单次模型请求输入超过 272,000 Token 时，整次请求的输入和缓存按两倍、输出按 1.5 倍计算。缺少可核对的单次明细时使用 CloudCLI 提供的本轮用量估算，无法区分的缓存会按普通输入计算。

**升级前请核对有额度限制的 Key。** 升级时自动按已保存的分类总量和基础标准价补算原先未计价的 GPT 用量。旧版缺少缓存明细，补算可能偏高，也不会从多轮总数推断单次长上下文。补算可能用完余额。重启不会重复计费，未知型号保留未计价标记。

Safe Code 根据当前 Key 的模型目录，将支持 Ultra 的 GPT 合并为一个模型选项。切换 Key 或刷新目录时重新核对权限。Claude 模型沿用原有 Ultracode 功能。

Mac 和 Windows 商店版共用 Code 的「思考深度 → Ultracode」开关。选中支持 Ultra 的 GPT 后，打开开关即使用 Ultra，关闭后按菜单勾选的普通档位发送。「最高」仍对应 max。切换时桌面端保留原模型 ID，Safe Code 仅在请求模型、会话模型和当前 Key 授权同时匹配时使用 Ultra 路由。无可用 Ultra 路由时按原档位发送。客户端直接启动已安装的 Claude Desktop，不修改应用文件或签名。此功能依赖桌面端保存的会话设置，更新后应复核。

Windows 独立安装版仍在匹配的 Claude Desktop 18.35363.2 松散资源上适配「思考深度」菜单，直接选择 Ultra。客户端核对发布者和菜单资源摘要，未匹配时保留网关原有的模型选项。

使用 GPT 时新建 Code 会话，同一 Codex 会话内可切换 GPT 模型。Claude 与 Codex 各自保存原生上下文。Codex 支持自动和手动模式，执行受原生工作区沙箱及按需审批限制。Claude 专用权限模式、账户额度尾注和单价不适用于 GPT。

旧后端的 `DESKTOP_LAUNCHER`、`Channel`、`Conversation` 及 `Manager` 中的直启分支都标记为**待删除**。禁止恢复、扩展或将它们用作兼容回退。网关内直接启动 CLI 的模型目录和订阅用量探测也待迁移并删除。

## 请求链路

CloudCLI 模式把 Claude Desktop 当作聊天界面。SafeCode 收到 Messages 请求后，从最后一条用户消息提取任务，再交给同一台 VPS 上的 CloudCLI。CloudCLI 自己启动 Claude Code，构建原生系统提示并加载项目工具。对于已绑定的本机目录，SafeCode 在会话首轮附加设备、项目根目录和现有执行通道的说明。续聊使用同一 CloudCLI 会话和原有上下文。已有会话升级后会在下一轮补发一次。若编辑历史删掉了携带说明的消息，网关会在替换消息中补回当前说明。

Claude Desktop 的系统提示、客户端工具定义、模型输出预算、全量历史和授权资料不随这条请求转发。SafeCode 在本地处理 Desktop 的网关连通性探测、起名和分支名建议。探测只验证 Desktop 到 SafeCode 的连通性。CloudCLI 用首条消息的开头生成会话标题，因此 SafeCode 将实际任务放在设备说明之前。短任务的标题仍可能带上部分设备说明。

## CloudCLI 功能清单与 Desktop 适配

以下是 CloudCLI 自托管 1.37.8 的功能和 SafeCode 的适配情况。部分功能需要先开启网关与 CloudCLI 的已认证连接。对话流使用 Messages SSE，执行详情可在 CloudCLI 原会话查看。

### 对话与执行

| CloudCLI 功能 | Claude Desktop 适配情况 |
| --- | --- |
| 文本聊天、流式输出和续聊 | **已接通。** 保留助手输出顺序和 CloudCLI 会话绑定，区分完成、上游失败和取消。开启回答翻译时，已完成的段落可逐段显示，代码围栏整段处理 |
| 项目归类、工作目录和设备隔离 | **已接通。** 按 Desktop 工作目录归到对应的 CloudCLI 项目，同名目录按设备隔离 |
| 会话标题、分支名建议和连通性探测 | 网关本地处理 Desktop 起名与探测。即使原会话正在回复，SDK 的 JSON 起名请求也可单独返回标题。普通对话的 CloudCLI 标题取首条任务开头。建议回复当前返回空结果 |
| 模型目录、同会话切换、推理强度和 1M 上下文 | **已接通。** 自动配置的网关读取 CloudCLI 模型目录及其档位和 1M 选项，手动配置使用管理员指定的模型范围。已认证的会话切换通过 CloudCLI 聊天接口更新同一会话的模型 |
| 思考状态、上下文压缩和截断 | 主助手的思考、上下文整理进度和日常工具通知通过原生 Messages 思考块展示，可在 Desktop 展开查看。正文显示任务接收、命令返回、文件修改和后台任务完成的简短提示，以及需要操作的提示和执行失败 |
| 工具执行、子代理、后台任务和工作流 | 工具结果按所属子任务显示摘要。任务清单区分待办、进行中和已完成。Bash 只显示执行状态。后台任务提示可打开原会话，查看完整详情或单独停止一项 |
| 选择题 `AskUserQuestion` | **原生接通。** 开启回答翻译时，网关翻译题目、选项和说明，并把选择对应回 CloudCLI 原题。单选、多选、自定义答案和跳过回到当前待答的执行 |
| 权限模式 | 新会话和首次导入的网页历史默认使用 Auto。可在 Desktop 现有模式选择器切换手动、计划和接受编辑。网关也识别原生 `dontAsk`。已有会话同步时保留本机选择 |
| 计划模式和 `ExitPlanMode` | 进入计划模式后，CloudCLI 在原会话拟定计划。支持计划预览的 Desktop 会在原生审阅面板展示正文和后续修订，用户可批准或拒绝。若本机计划已由用户编辑，保留本机内容，云端修订仍可在聊天中阅读 |
| 工具审批和记住许可 | **部分接通。** 开启一次性授权后，CloudCLI 发来的工具审批会在 Desktop 展示真实参数，并提供允许一次或拒绝。持久许可需在网页端设置 |
| MCP 交互表单 | 布尔值和单选枚举可用 Desktop 的原生选项卡填写。选择提交后，网关才把字段按原类型交回发起请求的服务。自由输入、外部授权或超出选项卡容量的表单可转到原网页填写，也可以直接拒绝 |
| 粘贴截图、图片和上传文档 | **已接通。** 内嵌 PNG、JPEG、GIF、WebP、PDF 和支持的文本附件通过 CloudCLI 上传接口随消息发送。单文件上限与 CloudCLI 对齐为 10 MiB，整体受 Messages 请求上限约束 |
| 生成图片和文件的预览、下载 | **部分接通。** 文本输出可见，二进制结果提示在 CloudCLI 查看 |
| 停止生成与断线恢复 | Desktop 断线后，任务在原 CloudCLI 会话继续，重发同一请求可取回已完成结果。Desktop 发来带原轮次停止标记的新消息时，网关只取消已验证的原任务。也可在 CloudCLI 原会话直接停止。等待选择框或计划确认时，用界面里的拒绝或跳过操作 |
| 编辑已发送消息后重发 | **已接通。** 同一 Desktop 会话可通过已验证的 CloudCLI 消息锚点回到编辑位置。启用后记录的新消息可映射锚点。远端历史发生变化时会提示冲突 |
| 从已有回复创建分支 | 回退编辑产生新桌面会话时，网关先核对原会话的设备配对，再由 CloudCLI 创建分支。历史核对通过后，新分支沿用原配对，原对话可以继续。同一个桌面分支重试时复用已返回的分支编号。若创建请求超时且未收到编号，请先在 CloudCLI 核对结果。刚同步的网页历史缺少桌面父会话记录时，分支使用桌面上可见的历史 |
| 侧问和侧聊 | 单次侧问使用主对话的可见文字，网关通过禁用工具的临时会话作答，按 Key 计量，完成后清理。提供独立侧聊面板的 Desktop 会从主会话创建分支。侧聊能引用分支点之前的内容并继续对话，关闭面板后可回到原会话续聊 |
| 运行中插话 | 能与当前运行轮次核对上的插话通过 CloudCLI 的 `chat.steer` 送入原任务。已提交的同一条引导可取回原结果 |
| Token 用量、上下文窗口和预先分词 | **部分接通。** 已展示运行后用量及上下文窗口。公开网关对 `/v1/messages/count_tokens` 探测返回 HTTP 404 |

分享 Key 后同步历史时，网关暂时无法读取正文会触发重试。全部待更新的会话都读取失败时，客户端会显示错误并保留已有记录；请让签发人检查网关的历史索引，恢复后再同步。

### CloudCLI 工作区和管理功能

| CloudCLI 功能 | Claude Desktop 适配情况 |
| --- | --- |
| 项目列表、收藏、归档、恢复、重命名 | 网关负责项目归类。这些管理操作在 CloudCLI |
| 历史发现、检索、归档、恢复、导出和会话复制 | Desktop 发起的对话可继续原 CloudCLI 会话。历史库、搜索和导出各自由客户端管理 |
| 网页侧问历史、草稿、队列和定时消息 | 网页管理这些记录。Desktop 原生侧问单独返回答案，两端各自保留侧问界面 |
| 终端、文件树、编辑器和文件管理 | 模型可通过已授权的 SafeCode 本机控制操作选定目录。CloudCLI 的交互终端和文件面板仍在 CloudCLI |
| Git 状态、差异、提交、分支、Worktree 和 GitHub 操作 | CloudCLI 管理界面提供这些功能。对话里能完成的命令取决于运行账户和工具权限 |
| Claude Code 斜杠命令、Skills、MCP 和项目记忆文件 | CloudCLI 运行时按 VPS 的项目和用户配置使用。Desktop 自己的菜单、插件和账号记忆各有配置 |
| 浏览器会话、语音转写和朗读 | CloudCLI 自带界面提供，取决于已启用的运行时与服务 |
| 通知、Web Push、Webhook 和用户偏好 | CloudCLI 管理。Desktop 收到的是当前对话的流式事件 |
| Cursor、OpenCode、多端界面、CloudCLI 插件和可选 TaskMaster | CloudCLI 功能。SafeCode 的 Claude Desktop 接入默认使用 Claude Code，按 Key 的模型范围提供 Codex |
| 账户登录、凭据、实例配置和 CLI 更新 | 由 CloudCLI 管理。Claude 官方账号的跨设备历史与账号偏好仍由 Claude 账户服务管理 |

桌面会话使用 CloudCLI 已认证的聊天接口。手动模式沿用原生工具审批规则，接受编辑模式允许工作目录内符合规则的编辑，`dontAsk` 会拒绝原本需要弹窗确认的操作。Auto 继续使用 Claude Code 的原生安全检查。桌面端和网关都需要更新才能传递只有本机知道的模式选择。遇到版本过旧或无法确认选择时，客户端会给出提示。SafeCode 利用 CloudCLI 的已认证控制通道提交选择、计划确认及停止指令。审批需要和同一轮里的待处理请求匹配，附件保存在 CloudCLI 的上传目录。

在 SafeCode 点击「打开 Claude Desktop」时，客户端会核对当前接入配置，并通过本机转发器查询网关的模型目录。若 Claude 早于本次接入启动，请完全退出后再打开。Windows 支持已注册的 Claude 应用和带 Anthropic 签名的独立桌面程序，macOS 按应用标识启动。未找到应用时会打开[Claude Desktop 官方下载页](https://claude.com/download)，安装后可以回到 SafeCode 重试。

Desktop 断线后，网关会继续接收这一轮的结果。重新连接时，如果任务仍在运行，请等待或在 CloudCLI 中停止它。完成后，在原对话重试可以取回同一模型与推理强度的结果。截图、附件、计划模式和从 Desktop 提交停止指令需要管理员先连接已有的 CloudCLI 网页账户，配置方法见下文。

网关保留原生会话的续聊关联，Messages 请求体上限为 64 MiB，包含客户端重传的旧历史。仅本轮新附件上传至 CloudCLI，单附件和文件数量遵循 CloudCLI 上传接口的限制。

### 桌面交互范围

Desktop 选项卡可显示最多四个问题。MCP 表单使用最多三个字段，最后一个问题专门确认提交或拒绝。可选字段可以留空，布尔值和枚举值按服务端声明的类型提交。超出这组范围时，选择「等待网页处理」，在原 CloudCLI 会话填完后，当前对话接着执行。

后台任务由 CloudCLI 所在的进程持有。Desktop 的单任务停止操作交给本机运行时，当前 Messages 请求未携带选中的任务 ID。要停远端的某一项，可以从后台任务提示打开原会话，按任务 ID 选择。终端、文件树、Git 面板和定时任务也在网页工作区操作。

## 准备

当前客户端将 VPS 上由 Safe Code 管理的 CloudCLI 更新到 1.37.13，保留更高版本和自行安装的服务。Mac 通过 SafeCode 已启用的「本机远程控制」连接到同一台 VPS。Mac 需有可用的 `/usr/bin/python3`，且 macOS 已允许该 SSH 登录账户访问所选目录。CloudCLI 用的是工作用户配置的 Claude 认证。面向用户的服务使用 Claude Console API Key 或支持的云提供商认证。[Anthropic 认证说明](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use)

在客户端使用「更新网关」可以同时更新已部署的标准管理网页。如果旧客户端已经更新网关但遗漏了网页，升级客户端后仍可用同一个入口补齐。完成后再检查网关和管理页的版本。客户端不会为未部署管理页的服务器创建站点。

手动部署 API 程序时，把本仓库 `tools/desktop-api/` 下的安装脚本及其 Python 文件，与 `src/SafeCode.Core/Remote/` 下的 `desktop_gateway.py`、`codex_bridge.zip` 放到同一目录。已有固定工作站配置的网关，使用 [网关安装脚本](../tools/desktop-api/install.sh) 保持监听地址为 `127.0.0.1`，继续使用原 HTTPS 入口或 SSH 通道。新部署的公网直连网关可通过 Safe Code 的「公网网关」安装和授权。自动创建账户的网关使用 CloudCLI 的标准工具审批。

在 Mac 启用「本机远程控制」，然后用 CloudCLI 服务的 Linux 工作账户运行配置工具。以下目录是公开示例，替换为目标 Mac 上的目录：

```sh
/usr/bin/python3 /opt/safe-code/desktop-api/configure_cloudcli.py \
  --workspace /Users/example/Desktop \
  --device-name "MacBook Air" \
  --model claude-haiku-5-5 --model claude-opus-5-5
```

提示出现后粘贴 CloudCLI 设置页生成的 Key。配置程序自动复用唯一可用的 SafeCode 控制身份。有多个连接时，可用 `--client-id` 指定已授权的连接。默认创建独立的 VPS 项目目录，`--project` 可以指定已有项目。若要把 CloudCLI 项目代理限制在专用工作目录和账户，请使用专用 CloudCLI 工作账户和独立项目。CloudCLI 自带的 Agent API 在 VPS 项目内运行工具时启用 `bypassPermissions`。[Agent 路由源码](https://github.com/siteboon/claudecodeui/blob/7e7452219d788847b607d369728085995db719f1/server/modules/agent/agent.routes.ts#L1044-L1051)

### 开启 Desktop 的交互和附件

已启用的 Safe Code 公网网关可以在桌面客户端的「网关设置」选择「补录 CloudCLI 网页授权」。填入在 CloudCLI 网页上可正常登录的账号，等网关空闲后保存。Safe Code 会验证登录、启用公网直连所需的桌面工具审批并重启网关；不必重建已签发的 Safe Code API Key。网关设置会显示服务是否已加载网页授权配置。

只用 CloudCLI API Key 授权的网关仍可处理普通文本，但不能使用截图、附件或计划模式。「开发者模式」是单独的 Key 设置，用于同步 CloudCLI 网页历史，不是传图开关。它只在已加载网页授权的网关上、通过直连 VPS 的网关管理编辑 Key 时显示。

在 VPS 网关使用的 Python 环境安装 `websocket-client`。Debian 和 Ubuntu 使用系统包 `python3-websocket`。已部署的网关可以用同一个工作账户执行以下命令开启原生选择框、计划确认、附件和停止生成。

```sh
/usr/bin/python3 /opt/safe-code/desktop-api/configure_cloudcli.py --desktop-questions
```

若网关直接监听公网地址，使用 `--desktop-questions --desktop-tool-approvals`，避免生成网关无法启动的配置。脚本成功后，待请求结束再重启 `safe-code-desktop-api.service`；无需重启 CloudCLI。

按提示输入已有的 **CloudCLI 网页账户**。SafeCode 通过本机 CloudCLI 登录接口换取短期会话令牌，登录资料保存在 VPS 工作账户权限为 `0600` 的网关配置中。Desktop 用户照常使用原有 SafeCode API Key。重新加载网关后，用户可以在 Desktop 直接完成选择和计划审批。待答请求最多保留五分钟。计划正文缺失或超过完整呈现上限时，可到 CloudCLI 查看并处理对应请求。用 `--no-desktop-questions` 清除此配置。

使用回环监听的自管网关也可以由服务器管理员提供短期 CloudCLI 会话令牌。将网关配置的 `desktopQuestions` 设为 `{"tokenFile":"/run/safe-code-cloudcli-session/session.jwt"}`。令牌文件由网关工作账户持有，权限为 `0600`，有效期不超过五分钟，由本机受信服务在到期前原子替换。SafeCode 只将它发送到本机 CloudCLI。公网直连模式不接受这项配置。

同会话切换模型和编辑重发也使用此认证。可编辑的消息需要在已启用认证的网关上完成并记录锚点。编辑仅调整对话历史，文件或终端产生的变更按其各自的操作处理。

### API Key 的工具权限

Claude Desktop Code 新会话默认使用 Auto。支持 Auto 的模型会使用 Claude Code 的原生安全检查。切换到手动、计划或接受编辑后，网关会沿用当前会话的选择。Desktop 的原生选择器决定哪些模式可用，例如选用 Haiku 时会提示该模型不支持 Auto。计划和工具需要批准时，用户可以在当前对话处理。管理员可独立配置网关前置审查。

卡片显示期间切换模型时，提交的选择仍会送给发出该卡片的运行任务。下一条普通消息会使用新选的模型。已结束的提问会提示重新提问。

### 启用 1M 上下文

确定 CloudCLI 登录的 Claude 提供方已经开放该型号的 1M 上下文后，用对应的网关允许列表型号开启。这里使用示例型号。

```sh
/usr/bin/python3 /opt/safe-code/desktop-api/configure_cloudcli.py --long-context-model claude-opus-5-5
```

有多个型号时可重复传入 `--long-context-model`。重载网关并刷新 Desktop 的网关接入配置后，已启用型号才会显示 1M 能力。SafeCode 用原型号的 `[1m]` 变体发给 CloudCLI，并在对话中显示 CloudCLI 上报的窗口大小。若回复上报了不同型号，Desktop 会显示型号差异。用 `--clear-long-context-models` 清除 1M 配置。

可通过 `--web-origin https://cloud.example.com` 指定 CloudCLI 网页的 HTTPS 地址，供计划确认、工具审批以及较旧客户端的提示打开原会话。省略该选项时，提示显示会话 ID。

配置完成后，重启 SafeCode API 服务，再使用 API Key 接入 Claude Desktop。准备阶段会通过已授权通道检查一次目标目录的读取权限，不发模型消息。CloudCLI 模式启用后，CloudCLI 或 Mac 控制连接出错会直接返回失败。

## 镜像站 HTTPS

点击网关设置里的「部署网站」后，SafeCode 根据网站的公网域名或 IP 向 Let’s Encrypt 申请证书。该地址的 TCP 80 必须可以从公网访问。浏览器仍从网站原来的 HTTPS 端口访问，网站证书与用于客户端配对的 API 网关证书分别保存。VPS 每四小时检查续期，换证后的网站连接会使用新证书。[IP 证书与有效期](https://letsencrypt.org/2026/03/11/shorter-certs-certbot/)

已有 Web 服务占用 80 时，部署程序会检查现有站点能否直接提供验证文件。如果提示验证路径不可用，请将该域名或 IP 的 `/.well-known/acme-challenge/` 映射到 VPS 的 `/opt/safe-code/mirror-site/acme-webroot/.well-known/acme-challenge/`，然后重新部署。容器内的反向代理需要把这段目录以只读方式挂载进去。VPS 使用 Certbot 签发 IP 证书时需要 5.4 或以上版本。

## Mac 文件权限

CloudCLI 项目中的 `safecode_host` MCP 工具通过原有通道操作选定目录。可以列出目录、读取及新建 UTF-8 文本文件，以及移动文件或文件夹。移动不覆盖已有目标，路径遍历和符号链接跨目录会被拒绝。CloudCLI 原生文件工具运行在 VPS，因此处理 Mac 文件时应选用这一组工具。已有「本机远程控制」可用来管理更广的设备操作。

用 `--workspace` 指定主工作区，用 `--allow-workspace` 添加其它可访问的目录。SafeCode 按会话的实际选择将文件工具限定在对应文件夹。授权范围之外的目录可以归档对话。检查工作区或在后台保活时无需发送模型消息。

自用部署可在配置时加上 `--allow-ssh-shell`。网关会从现有的 SafeCode 本机远程控制配置读取 SSH 命令，并在已授权项目的任务说明中提供给 CloudCLI。该模式取消 SafeCode 为这些项目注册的文件工具。通过 SSH 执行的命令使用 Mac 登录账户的权限。

要移除此绑定，以同一个 VPS 工作账户运行以下命令，再重启网关或重新开启 SSH 接入：

```sh
/usr/bin/python3 /opt/safe-code/desktop-api/configure_cloudcli.py --disable
```
