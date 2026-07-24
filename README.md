# WeCom Vision Reply

基于 Windows 桌面视觉的企业微信智能回复 Agent Skill。程序监听已授权的企业微信窗口，优先使用本地截图变化检测与 OCR 识别消息；当本地结果不可靠时，再调用兼容 OpenAI SDK 的多模态模型理解界面，并通过白名单、群聊规则、敏感词、置信度、去重和每日限额等策略决定是否生成或发送回复。

> 本项目通过桌面界面完成识别和操作，并非企业微信官方 API 客户端。请仅在账号所有者明确授权的环境中使用，并先完成 dry-run 验证。

## 目录

- [功能特性](#功能特性)
- [技术方案](#技术方案)
- [运行环境](#运行环境)
- [安装](#安装)
- [配置](#配置)
- [使用方法](#使用方法)
- [运行模式](#运行模式)
- [数据与日志](#数据与日志)
- [安全策略](#安全策略)
- [常见问题](#常见问题)
- [作为通用 Agent Skill 使用](#作为通用-agent-skill-使用)
- [开发与验证](#开发与验证)
- [已知限制](#已知限制)
- [合规说明](#合规说明)

## 功能特性

- 自动发现、恢复并激活企业微信窗口，支持 `WXWork`、`WXWorkWeb` 和 `WeCom` 等进程名。
- 分区域监听会话列表和聊天区域，结合像素变化、未读红点及周期扫描发现新消息。
- 优先使用本地 RapidOCR；识别存疑时可回退到配置的多模态模型进行截图分析。
- 支持多个私聊和群聊，自动定位左侧未读白名单会话并确认右侧聊天标题。
- 群聊支持必须 `@` 当前账号、指定成员或 `all` 全部成员等规则。
- 支持客服、闺蜜和自定义智能体人设，回复策略优先于人设指令。
- 按会话持久化上下文，使用“历史摘要 + 最近原始消息”生成连续回复。
- 包含敏感内容转人工、置信度门槛、消息去重、重试限制和每日回复上限。
- 发送前自动恢复最小化窗口并刷新坐标，发送后使用本地 OCR 或多模态模型验证最新回复气泡。
- 使用 SQLite 保存审计状态与上下文，使用 JSONL 记录运行事件。
- 提供只读诊断、仅本地监听、单次 dry-run 和本地模板回复等测试模式。
- 使用标准 `SKILL.md`、`scripts/` 和 `references/` 结构，可由支持 Agent Skills 的多种智能体安装和调用。

## 技术方案

### 简易流程

```mermaid
flowchart TD
    A[发现并截图企业微信窗口] --> B{界面是否变化或到达周期扫描时间}
    B -- 否 --> A
    B -- 是 --> C[本地 RapidOCR 与布局分析]
    C --> D{结果是否可靠}
    D -- 否 --> E[兼容 OpenAI SDK 的多模态模型分析截图]
    D -- 是 --> F[得到会话、发送者和最新消息]
    E --> F
    E -->|仍不确定| Z[停止自动处理并记录日志]
    F --> G[写入该会话的上下文事件]
    G --> H{策略与安全检查}
    H -->|不允许或敏感| I[转人工或停止]
    H -->|允许| J[加载历史摘要与最近消息]
    J --> K{上下文是否超过阈值}
    K -- 是 --> L[文本模型压缩旧上下文]
    K -- 否 --> M[生成当前回复]
    L --> M
    M --> N{dry-run}
    N -- 是 --> O[只保存草稿结果和审计记录]
    N -- 否 --> P[写入输入框并发送]
    P --> Q{回复气泡是否验证成功}
    Q -- 是 --> R[记录已发送回复到会话上下文]
    Q -- 否 --> S[停止重发并转人工]
```

### 分层设计

| 模块 | 作用 |
| --- | --- |
| `scripts/desktop.py` | Windows 窗口发现、截图、激活、输入和发送 |
| `scripts/ocr.py` | RapidOCR 初始化、全窗口与指定区域 OCR |
| `scripts/local_vision.py` | 标题、消息方向、发送者、未读红点和会话列表分析 |
| `scripts/mimo_client.py` | OpenAI SDK 兼容的模型客户端：界面分析、文本回复、上下文压缩和发送验证 |
| `scripts/policy.py` | 白名单、群规则、敏感词、置信度和每日限额判断 |
| `scripts/state.py` | SQLite 去重、重试、审计、会话事件和摘要存储 |
| `scripts/run_watcher.py` | 监听循环与完整业务编排 |
| `scripts/config.py` | `.env` 与 YAML 配置加载、校验和默认值 |

### 本地优先的视觉策略

程序不会默认把所有截图都交给大模型。一次有效扫描通常按照以下顺序处理：

1. 本地计算会话列表和聊天区域的视觉变化。
2. 使用 RapidOCR 识别文本框、置信度和位置。
3. 根据聊天标题、消息左右方向、群发送者标签和未读红点进行本地判断。
4. 本地结果可靠时直接进入策略判断。
5. 本地结果存疑且启用了 `multimodal_fallback` 时，才将当前企业微信截图和 OCR 提示发送给配置的模型 API。
6. 多模态仍无法确定会话或消息正文时，不执行发送。

### 会话上下文

每个会话使用独立的上下文，不会在不同联系人或群聊之间串联。数据库保存每条唯一、有效识别的消息，包括发送者、识别来源、置信度和时间；经过界面验证的自动回复会作为正常助手消息进入历史，未验证的发送尝试会标记为 `unverified` 后保留，避免后续回复丢失上下文。

发送给回复模型的上下文受到字符数限制。未压缩消息超过阈值后，旧消息会被整理为滚动摘要，同时保留最近若干条原始消息。压缩不会删除 SQLite 中的原始上下文事件，因此仍可审计。

## 运行环境

- Windows 10/11
- 桌面版企业微信
- Python 3.11 或更高版本
- 可访问兼容 OpenAI SDK `chat.completions` 协议的模型 API
- 一个支持图片输入的视觉模型，以及一个可生成文本的对话模型；若同一模型同时支持两种能力，也可以填写相同模型 ID
- 建议使用独立 Python 虚拟环境

当前实现依赖 Windows 窗口接口和桌面自动化库，不支持无桌面的服务器环境。

## 安装

### 1. 获取代码

```powershell
git clone <your-repository-url>
cd wecom-vision-reply
```

### 2. 创建虚拟环境

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
```

### 3. 安装基础依赖

```powershell
pip install -r requirements.txt
```

### 4. 安装本地中文 OCR（推荐）

```powershell
pip install -r requirements-ocr.txt
```

如果不安装 RapidOCR，可将 `ocr.backend` 设置为 `multimodal`；设置为 `auto` 时，程序会优先尝试 RapidOCR，不可用时交由配置的多模态模型分析。

## 配置

### 1. 配置 API 环境变量

复制环境变量模板：

```powershell
Copy-Item .env.example .env
```

编辑 `.env`：

```dotenv
OPENAI_API_KEY=your_api_key
```

在 YAML 中配置任意兼容 OpenAI SDK 的接口地址和模型 ID：

```yaml
models:
  # true：监听脚本直接调用下方模型；false：由调用此 Skill 的宿主智能体完成推理。
  use_project_model: true
  base_url: "https://api.example.com/v1"
  api_key_env: "OPENAI_API_KEY"
  vision_model: "your-vision-model"
  text_model: "your-text-model"
```

接口至少需要兼容 `OpenAI(api_key=..., base_url=...)` 和 `client.chat.completions.create(...)`。视觉模型还需要支持 OpenAI 消息格式中的 `image_url` 图片输入，并能够按提示返回 JSON；文本模型需要支持普通文本对话。接口供应商和具体模型均不受限制。

如果 `models.use_project_model: false`，监听脚本不会读取 API Key 或调用外部模型；它会在需要图片理解或生成回复时返回宿主智能体接管状态。以 Codex 调用此 Skill 时，由 Codex 直接分析已授权截图并起草回复。此模式不能让独立 Python 进程“自动调用 Codex”，因此不适合无人值守自动发送；请先保持 `policy.dry_run: true`。

不要把 `.env` 或真实 API Key 提交到 Git 仓库。本地 YAML、SQLite 数据库、日志和诊断截图也可能包含联系人名称或聊天数据，提交前应确认 `config.local.yaml`、`config.*-local.yaml`、`audit*.db`、`logs/` 和 `artifacts/` 已被忽略。

### 2. 创建业务配置

```powershell
Copy-Item config.example.yaml config.local.yaml
```

至少需要确认以下配置：

```yaml
account:
  # 当前企业微信账号在群聊中的可见名称
  display_name: "客服助手"
  mention_aliases: ["@客服助手"]

agent:
  # 支持 客服、闺蜜、自定义，或带 custom_instructions 的其他类型
  type: "客服"
  name: "小微"
  custom_instructions: ""

scope:
  max_auto_replies_per_day: 100
  conversations:
    - name: "示例联系人"
      type: "private"

    - name: "示例客户群"
      type: "group"
      require_mention: true
      # 空列表表示继承 account.mention_aliases
      mention_aliases: []
      # all 必须单独使用；也可改为具体成员名称列表
      allowed_senders: ["all"]

policy:
  # 初次部署必须保持 true
  dry_run: true
  minimum_vision_confidence: 0.90
  minimum_reply_confidence: 0.85
  max_retry_attempts: 3
  sensitive_terms: ["报价", "合同", "付款", "发票", "投诉", "隐私"]

context:
  enabled: true
  compact_after_messages: 24
  keep_recent_messages: 12
  max_prompt_chars: 6000
  summary_max_chars: 2000
```

会话名称必须与企业微信界面显示的标题一致。名称属于每个租户自己的授权数据，核心程序没有写死任何联系人或群名。空的 `scope.conversations` 只允许观察，不允许真实发送。

完整字段说明见 [`references/config-schema.md`](references/config-schema.md)。

## 使用方法

### 1. 运行自测

```powershell
python scripts/self_test.py
```

预期输出：

```text
self_test: ok
```

### 2. 本地窗口与 OCR 诊断

该命令默认不保存截图，也不会调用任何外部模型 API：

```powershell
python scripts/diagnose_local.py --config config.local.yaml --activate
```

需要校准 OCR 坐标时：

```powershell
python scripts/diagnose_local.py `
  --config config.local.yaml `
  --activate `
  --navigate `
  --show-ocr-lines `
  --save-screenshot artifacts/diagnose.png
```

`--navigate` 只会点击与配置白名单完全匹配的会话，不调用外部 API。

### 3. 测试输入框但不发送

```powershell
python scripts/test_input_local.py `
  --config config.local.yaml `
  --text "输入框测试"
```

该脚本会写入、验证并清空输入框，不按 Enter 发送。

### 4. 单次分析

```powershell
python scripts/run_watcher.py `
  --config config.local.yaml `
  --activate `
  --once `
  --verbose
```

`--once` 无论 YAML 如何配置都会强制 dry-run，只分析当前界面并生成审计记录，不发送消息。

### 5. 持续本地监听

```powershell
python scripts/run_watcher.py `
  --config config.local.yaml `
  --activate `
  --local-only `
  --verbose
```

该模式不会调用外部模型 API，也不会发送消息，适合校准多会话导航、OCR 和未读红点检测。

### 6. 持续 dry-run

保持配置中的 `policy.dry_run: true`：

```powershell
python scripts/run_watcher.py `
  --config config.local.yaml `
  --activate `
  --verbose
```

程序会持续监听并调用模型生成草稿，但不会操作发送。

### 7. 启用自动回复

确认日志中的会话、发送者、消息方向和回复内容均稳定后，将配置改为：

```yaml
policy:
  dry_run: false
```

然后启动：

```powershell
python scripts/run_watcher.py `
  --config config.local.yaml `
  --activate `
  --verbose
```

程序使用与审计数据库绑定的单实例锁。同一配置启动第二个监听进程时会退出，避免同一条消息被多个进程重复回复。

## 运行模式

| 参数 | 模型调用 | 发送消息 | 用途 |
| --- | --- | --- | --- |
| `--once` | 可能调用 | 否 | 单次截图分析和草稿验证 |
| `--local-only` | 否 | 否 | 本地 OCR、界面识别和导航调试 |
| `--local-template-reply` | 否 | 取决于 `dry_run` | 使用 `policy.handoff_message` 作为固定回复 |
| 无模式参数 | 是 | 取决于 `dry_run` | 正常持续监听 |
| `--activate` | 不影响 | 不影响 | 启动时尝试恢复并激活企业微信窗口 |
| `--verbose` | 不影响 | 不影响 | 在终端打印每次处理结果 |

`--local-only` 与 `--local-template-reply` 不能同时使用。

## 数据与日志

默认输出：

- `audit.db`：SQLite 审计数据库，保存消息指纹、决策、重试状态、会话上下文事件和压缩摘要。
- `logs/events.jsonl`：运行事件日志，包括视觉变化、OCR 状态、导航、策略结果、压缩和发送验证。
- 截图默认只在内存中处理；只有显式使用 `--save-screenshot` 才会写入磁盘。

上下文功能会在 SQLite 中保存识别到的消息正文。请限制数据库文件访问权限，并根据企业的数据保留和隐私政策进行备份、清理或加密。

## 安全策略

- 仅处理 `scope.conversations` 明确授权的会话。
- 群聊可要求 `@` 当前账号，并限制允许回复的成员。
- 命中敏感词、置信度不足或达到每日限额时不自动回复。
- 多模态识别无法确定会话、发送者或消息正文时停止操作。
- 发送后必须验证最新的出站气泡；无法验证时转人工，不自动重复发送。
- 登录二维码或安全验证界面会在本地阻断，不交给回复流程。
- API Key 只从 `.env` 或进程环境变量读取，不应写入 YAML、日志或截图。
- 启用多模态回退表示当前企业微信窗口截图和 OCR 提示可能发送到配置的外部模型 API，部署前必须获得授权。

## 常见问题

### 找到进程但窗口无法激活

先运行：

```powershell
python scripts/diagnose_local.py --config config.local.yaml --activate
```

程序会优先尝试恢复和前置窗口；Windows 拒绝前台切换时，监听程序仍会尝试直接截图。请确认企业微信主窗口不是登录验证页，并避免以不同权限级别运行企业微信和 Python。

### 一直显示 `no_visual_change`

- 使用 `--once` 强制进行一次扫描。
- 检查 `window.change_regions` 是否覆盖左侧会话列表和右侧聊天区。
- 调低 `change_pixel_ratio` 或缩短 `force_scan_interval_seconds`。
- 使用 `--show-ocr-lines` 确认截图内容和 OCR 坐标。

### 群聊有未读红点但没有自动打开

- 确认群名已加入 `scope.conversations` 且 `type: group`。
- 确认左侧列表中的群名完整可见并与配置完全一致。
- 检查 `vision.conversation_list_area` 和 `unread_badge_row_tolerance`。
- 使用诊断脚本的 `--navigate` 验证本地会话定位。

### 识别到消息但没有回复

重点检查 `logs/events.jsonl` 中的 `reason` 字段，常见原因包括：

- `dry_run` 仍为 `true`
- 会话不在白名单
- 群消息没有 `@` 当前账号
- 群成员不在允许列表
- 命中敏感词
- 视觉或回复置信度不足
- 消息已处理
- 达到每日回复上限
- 输入框位置无法确认

### RapidOCR 不可用

安装可选依赖：

```powershell
pip install -r requirements-ocr.txt
```

也可以将 `ocr.backend` 改为 `multimodal`，或使用 `auto` 自动回退。

## 项目结构

```text
wecom-vision-reply/
├── agents/
│   └── openai.yaml
├── references/
│   └── config-schema.md
├── scripts/
│   ├── config.py
│   ├── desktop.py
│   ├── diagnose_local.py
│   ├── local_vision.py
│   ├── mimo_client.py
│   ├── ocr.py
│   ├── policy.py
│   ├── run_watcher.py
│   ├── self_test.py
│   ├── state.py
│   └── test_input_local.py
├── .env.example
├── config.example.yaml
├── requirements.txt
├── requirements-ocr.txt
└── SKILL.md
```

## 作为通用 Agent Skill 使用

本项目采用 [Agent Skills 开放规范](https://agentskills.io/specification)的目录结构：`SKILL.md` 提供名称、触发描述和执行原则，`scripts/` 提供可执行能力，`references/` 提供按需读取的配置说明。只要智能体能够读取本地文件、执行 Python/PowerShell，并获得 Windows 桌面操作权限，就可以安装和调用本项目。

自然语言调用并不绕过宿主智能体的权限机制。安装依赖、写入配置、访问网络、截图或操作企业微信时，智能体仍应按自身规则请求用户授权。

### 多种智能体的安装位置

| 智能体/宿主 | 推荐安装位置 | 调用方式 |
| --- | --- | --- |
| Codex | `%USERPROFILE%\.codex\skills\wecom-vision-reply` | 自然语言，或显式写 `$wecom-vision-reply` |
| Claude Code | 个人：`~/.claude/skills/wecom-vision-reply`；项目：`.claude/skills/wecom-vision-reply` | 自然语言自动触发，或 `/wecom-vision-reply` |
| OpenClaw | 工作区：`<workspace>/skills/wecom-vision-reply`；个人共享：`~/.agents/skills/wecom-vision-reply`；托管：`~/.openclaw/skills/wecom-vision-reply` | 自然语言自动触发，或使用 Skill 名称对应的命令 |
| 其他支持 Agent Skills 的智能体 | 放入该宿主配置的 Skill 搜索目录 | 自然语言描述任务，宿主根据 `description` 自动选择 |
| 尚未原生支持 Agent Skills 的智能体 | 保留仓库目录，授予只读和命令执行权限 | 明确要求先读取仓库中的 `SKILL.md` 再执行 |

Codex 对 Agent Skills 格式的支持可参考 [OpenAI Academy Skills 资料](https://academy.openai.com/en/public/clubs/work-users-ynjqu/resources/skills)，Claude Code 的目录与调用规则见[官方 Skills 文档](https://code.claude.com/docs/en/slash-commands)，OpenClaw 的加载路径见[官方 Skills 文档](https://docs.openclaw.ai/skills)。不同版本的宿主路径可能变化，应以对应产品的当前文档为准。

### 使用自然语言安装

把下面的内容发送给具有文件和终端工具的智能体，将仓库地址替换为实际地址：

```text
请从 <GitHub 仓库地址> 安装 wecom-vision-reply Agent Skill。

要求：
1. 先检查仓库中的 README.md、SKILL.md、requirements.txt 和脚本，不执行来源不明的命令。
2. 将整个 wecom-vision-reply 目录安装到你当前宿主的个人 Skill 目录；如果不支持 Agent Skills，则保留在工作区并把 SKILL.md 作为执行说明。
3. 在项目目录创建 Python 3.11+ 虚拟环境，安装 requirements.txt；询问我是否安装可选的 requirements-ocr.txt。
4. 从 config.example.yaml 创建私有的 config.local.yaml，不要修改或提交模板。
5. 从 .env.example 创建 .env，但不要让我在聊天中发送 API Key；提示我在本机自行填写。
6. 只运行 python scripts/self_test.py 和本地诊断。保持 policy.dry_run=true，不启动真实自动回复。
7. 完成后告诉我安装目录、测试结果、仍需填写的配置和下一条安全测试命令。
```

这段指令适用于 Codex、Claude Code、OpenClaw，以及其他能够读写文件并执行命令的本地智能体。宿主如果没有桌面控制能力，仍可完成安装和配置，但无法直接操作企业微信窗口。

### 使用自然语言调用

安装后无需记忆脚本参数，可以直接描述目标。例如：

```text
使用企业微信视觉回复技能，检查我的配置并运行一次 dry-run，不要发送消息。
```

```text
使用 wecom-vision-reply，把“售后服务群”加入群聊白名单；只有 @客服助手 时回复，允许所有群成员触发。修改后运行自测。
```

```text
使用企业微信视觉回复技能，以客服智能体监听所有已配置会话。先启动 local-only 调试并解释日志，不要开启真实发送。
```

```text
读取当前仓库的 SKILL.md，诊断为什么有未读红点却没有切换会话。只检查日志和本地 OCR，不调用外部模型。
```

当用户明确确认发送权限后，可使用：

```text
使用企业微信视觉回复技能，确认配置中的 dry_run、白名单、群聊 @ 规则和敏感词均正确；展示将要执行的命令，得到我确认后再启动自动回复。
```

对于支持显式 Skill 名称的宿主，也可以使用 `$wecom-vision-reply`、`/wecom-vision-reply` 或宿主规定的等价语法。自然语言触发依赖 `SKILL.md` 中的 `description`，因此不要求所有智能体采用相同的命令前缀。

## 开发与验证

修改配置解析、视觉判断、策略或状态管理后，至少运行：

```powershell
python -m compileall scripts
python scripts/self_test.py
```

如果项目作为 Codex Skill 发布，还应使用 Codex 的 Skill 校验工具检查 `SKILL.md` 和元数据。

## 已知限制

- 企业微信版本、主题、显示缩放和窗口布局变化可能影响视觉区域与 OCR 坐标。
- 只能处理当前屏幕中可见且能通过视觉确认的会话和消息。
- 图片、语音、文件、引用消息和复杂富文本的语义识别能力取决于多模态模型。
- 桌面视觉自动化不具备官方 API 的稳定性，生产使用必须保留人工接管和运行监控。
- 当前实现面向 Windows 桌面版企业微信。

## 合规说明

本项目用于已授权的企业内部自动化、测试和辅助回复。使用者需要自行遵守企业微信服务条款、所在地区法律法规以及企业的数据安全、隐私和客户沟通制度。请勿将其用于未授权账号、绕过平台控制、批量骚扰或欺骗性消息发送。
