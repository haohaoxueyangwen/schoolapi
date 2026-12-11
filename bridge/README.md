# SchoolAPI Bridge

把上海科技大学 GenAI 网页会话接到本机 API，在 DSH 等客户端中使用学校网页额度，并由客户端执行命令行等操作。

默认使用 OpenAI Responses 接入 DSH，并提供 OpenAI Chat Completions 与翻译专用通道。学校侧接收文字操作说明和必要结果，本地桥接把模型的动作请求转换为标准工具调用。模型选择由每次请求中的 `model` 决定，列表从学校动态获取。

## 三步使用

1. 安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)。Windows 首次需要验证码登录时使用电脑上已有的 Microsoft Edge。
2. 解压或克隆本仓库，双击 `start-schoolapi.bat`。首次在输入框填写 **`账号@密码`**，以后自动复用本机凭据。学校要求验证码时，在自动打开的学校登录页完成验证并点击登录。
3. 保持服务窗口运行，在 DSH 中添加自定义提供商，按下表填写。已配置好提供商的 DSH 可直接在模型菜单切换带“学校”前缀的模型。

| 配置项 | DSH 填写内容 |
|---|---|
| API 协议 | `OpenAI Responses` |
| 基础 URL | `http://127.0.0.1:5000/v1` |
| API Key | `local-proxy` |
| 模型 ID | 点击获取可用模型，按学校实际返回值选择 |

OpenAI 兼容客户端使用 `http://127.0.0.1:5000/v1`，密钥和模型 ID 相同。例如学校当前的 DeepSeek ID 为 `deepseek-pro`，Qwen 为 `qwen-instruct`，Kimi 为 `Kimi-k3`。实际 ID 以 `/v1/models` 返回为准。

### Responses API

从 0.1.8 起支持 `POST /v1/responses`，Base URL 为 `http://127.0.0.1:5000/v1`，使用同一本地密钥。接口形式参考 [OpenAI Responses](https://developers.openai.com/api/reference/resources/responses/methods/create) 和[流式事件定义](https://developers.openai.com/api/reference/resources/responses/streaming-events)。

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:5000/v1", api_key="local-proxy")
response = client.responses.create(
    model="deepseek-pro",
    input="请用一句话解释波前传感。",
    reasoning={"effort": "none"},
)
print(response.output_text)

# 使用相同接口接收增量文本
with client.responses.stream(model="deepseek-pro", input="解释参考波前的作用。") as stream:
    for event in stream:
        if event.type == "response.output_text.delta":
            print(event.delta, end="", flush=True)
    final = stream.get_final_response()
```

Python SDK 需单独安装；在包目录执行 `uv sync --locked --group integration` 也会安装验收所用 SDK。0.1.9 起，启动入口仅注册 OpenAI 接口，DSH 统一使用 Responses。

支持的内容：

- 字符串或文本消息数组 `input`、本轮 `instructions`、`reasoning.effort` 思考开关和 `max_output_tokens`。
- 流式 `response.created`、文本/思考增量、函数参数、输出项完成及 `response.completed`；异常返回 `response.failed`，不伪装成成功。
- `tools` 中的 `type: function`、`tool_choice` 和 `parallel_tool_calls`。函数参数按声明的 JSON Schema 在本地验证，外部 Schema 引用不受支持；整批验证通过才发布可执行项。
- 将模型返回的 `function_call` 交给客户端执行，用相同 `call_id` 提交 `function_call_output`。请求中的完整历史或 `previous_response_id` 都可用于接续；桥接不执行命令，不自动补问。
- `GET /v1/responses/{id}` 与 `DELETE /v1/responses/{id}`，受相同本地密钥保护。`store` 默认开启，缓存仅在当前进程内存中，最多 64 条、总计 32 MiB、保留一小时。重启、超时或淘汰后返回 404，应重发完整历史；`store: false` 不保存。`instructions` 不随 `previous_response_id` 自动继承，需要时每轮提供。

当前只实现文本与客户端函数工具，不实现图片/音频输入、托管搜索、文件搜索、计算机工具、WebSocket、后台生成、Conversations、结构化输出格式或加密思考回放。不支持的这些能力会明确报错。兼容 DSH 请求可选的 `reasoning.encrypted_content` 字段；学校没有该数据时明确返回 `null`，不制造密文，仍转发真实思考内容，外来非空密文回放会拒绝。温度、top-p 等采样参数未映射到学校端，不保证完全替代所有依赖官方 OpenAI 特性的应用。翻译专用通道仍使用 Chat Completions。

### 翻译专用 API

翻译客户端可使用基础 URL `http://127.0.0.1:5000/translation/v1`、密钥 `local-proxy`、模型 `deepseek-pro`。该 OpenAI 兼容通道固定使用学校 DeepSeek 并关闭思考，不接受工具调用；即使客户端请求开启思考，也保持关闭。模型列表位于该基础 URL 下的 `/models`。

翻译通道有独立的学校会话，与普通 Agent 接口共用单请求队列。翻译会话 ID 保存在 `~/.claude/genai-dialogs.json`，重启 API 后仍复用；该本机文件不随源码包分发。可用 `GENAI_DIALOG_FILE` 指定其他本机存储位置。带本地密钥调用 `GET /translation/session` 可核对当前会话及模式；`POST /translation/reset` 只新建并保存翻译会话，`POST /reset` 只新建普通会话。翻译客户端每次仅提交当次选段，不附加研究对话历史。

已完成的回复会立即返回，单请求限速间隔只约束下一次请求。翻译仍可能等待同一队列内的研究请求；日志中的 `queue_wait_ms` 可区分排队与模型生成耗时。

从 0.1.6 起，所有请求按先到先处理的顺序排队，取消的等待请求会移出队列，仍保持单个学校请求。`GET /health` 和带本地密钥的 `GET /context` 返回 `request_queue.busy` 与 `request_queue.queued`。更新或重启前等待两者分别为 `false` 和 `0`，避免打断正在生成或排队的任务。

首次启动会自动创建虚拟环境并安装锁定的依赖，不需要自己逐个安装 Python 库。此包是源码包，需要安装依赖时能访问包仓库。

## 常用入口

| 文件 | 用途 |
|---|---|
| `start-schoolapi.bat` | 启动 API，首次输入登录信息 |
| `update-login.bat` | 更换本机保存的账号或密码 |
| `relogin.bat` | 学校要求验证码时完成一次网页登录，自动保存新的登录会话 |
| `check-api.bat` | 检查 API 和学校模型列表，不提交模型生成请求 |
| `sync-models.bat` | 把学校全部对话模型同步到现有 DSH 桌面配置 |
| `verify-dsh.py` | 用 DSH SDK 执行一次真实命令并核对回传结果 |

双击 `sync-models.bat` 时，默认读取 `DSH_HOME` 或 `~/.dsh`。找不到现有配置时会弹出目录选择框，选择包含 `profiles` 和 `.credentials.yaml` 的 **DSH 数据目录**。成功后将路径保存到本机 `settings.local.json`，下次不用重新选择。同步不需要 Node.js 或 DSH 源码目录。

同步只更新统一的 `school-web` 提供商（显示为“学校 GenAI（Responses）”）和它的本地密钥引用，保留其他配置。旧学校 Anthropic 路由原位替换为 Responses，重复的 `school-deepseek-responses` 路由移除，默认选择和压缩策略迁移到统一提供商。全部学校对话模型出现在同一模型菜单，后续重新同步不会恢复 Anthropic。原配置备份位于 DSH 数据目录下的 `schoolapi-backups`。该目录属于本机数据，不需要上传 GitHub。也可复制 `settings.example.json` 为 `settings.local.json` 后自行填写目录。

学校路由的流式空闲等待设为 15 分钟，供串行排队和缓冲工具回复使用。SSE ping 只维持连接，不能代替 DSH 对实际模型输出的等待计时；超长队列仍可能超时，不建议同时启动大量批次。学校连接本身的无输出或网络超时会另行报错。

## 本地对话与学校对话

DSH 会自动发送本地会话标识。新对话首次发消息时，在学校端建立独立会话；继续同一对话、回传工具结果、压缩上下文或切回旧对话时，复用它对应的学校会话。不同对话即使第一句话完全相同，也不会共用学校会话，无需修改 DSH 配置。

其他 API 客户端可提供下列任意一种会话标识：

| 位置 | 示例 |
|---|---|
| HTTP 请求头 | `X-SchoolAPI-Session-ID: my-chat-id` |
| 请求体元数据 | `"metadata": {"schoolapi_session_id": "my-chat-id"}`（也支持 `session_id`） |
| Responses 请求体 | `"prompt_cache_key": "my-chat-id"`（DSH 自动提供） |

标识应在同一对话中保持一致，新建对话时更换。映射在 API 重启后仍保持稳定，只使用标识生成学校会话 ID，不保存聊天正文。成功响应的 `X-SchoolAPI-Chat-Group` 请求头可用于核对。

Responses 的 `previous_response_id` 会继承原学校会话；与明确指定的另一会话混用时拒绝生成。独立的 Responses 请求没有会话标识和续接 ID 时，各自创建新学校会话。发送完整历史的客户端应同时提供会话标识；重启后的历史重放仍遵循原本机缓存边界。Chat Completions 未指定会话标识时保留旧版默认会话与 `/reset` 行为。

划词翻译继续使用独立、持久保存的 Flash 翻译会话，关闭思考，不随普通对话切换。

## 验证是否真正可用

先启动 API，再在包目录打开 PowerShell。

```powershell
# 检查服务与登录，不消耗模型生成额度
uv run --locked check_api.py

# 提交一次真实国产模型回复检查，会使用学校额度
uv run --locked check_api.py --chat deepseek-pro

# 实际调用 DSH SDK，运行一次 PowerShell 六位随机数命令
uv run verify-dsh.py --model deepseek-pro
```

最后一项会核对一次命令、一次结果、相同的调用 ID，以及最终回答中的数字与真实输出一致。它需要 Windows、PowerShell 7（`pwsh`）及 SDK 首次下载所需的网络。也可以直接在 DSH 普通 Agent 模式发送“请在本机使用 PowerShell 生成一个六位随机数，然后告诉我实际输出”。权限由 DSH 自身设置管理。

## 命令行使用

```powershell
# 查看选项
uv run --locked schoolapi.py --help

# 隐藏输入账号@密码并保存，然后启动
uv run --locked schoolapi.py --setup-token --api-key local-proxy

# 复用已保存凭据，查询学校实际模型列表
uv run --locked schoolapi.py --check-login

# 端口和请求间隔可调，保持单并发
uv run --locked schoolapi.py --login-window --port 5001 --interval 2 --api-key local-proxy

# 在写入 DSH 前先验证配置
uv run --locked sync_dsh.py --dsh-home "D:\path\to\dsh-home" --dry-run
```

调整端口后，在 DSH 中填写相应地址；同步与检查脚本可用 `--base-url http://127.0.0.1:5001`。本地密钥可用 `--api-key` 修改，客户端和同步脚本应填写相同密钥。密钥示例 `local-proxy` 仅用于本机连接。

## 登录与运行说明

- 默认凭据文件是用户目录下的 `~/.claude/genai-token.txt`，保存输入的账号@密码或令牌；会话缓存为 `~/.claude/genai-session.json`。换包、换目录后继续复用同一用户目录里的凭据。
- 有效访问令牌优先复用；令牌失效后先用 `~/.claude/genai-sso.json` 中的学校统一认证会话静默续登，无需打开网页。统一认证会话失效后再使用保存的账号密码登录。网页登录产生的会话会在关闭窗口前保存，API 重启后继续复用。
- 学校明确要求验证码时，仍需在学校正常登录页面完成一次验证；更新后的会话自动保存。保存的账号密码被拒绝时暂停重复提交，可用 `update-login.bat` 更新。并发请求对同一个失效令牌共用一次续登，不反复触发登录。
- 用户凭据、浏览器登录数据和 DSH 的其他密钥均不随源码包分发。不要把本机凭据文件放进仓库。
- 默认监听 `127.0.0.1:5000`，一次处理一个上游请求，两次之间间隔一秒。关闭服务窗口会停止 API。
- 浏览器标签页可以关闭。访问学校服务所需的校园网络条件与原网页相同。
- 一个进程复用一个学校对话组。重新启动服务或带本地密钥调用 `POST /reset` 可新建对话组，客户端提交的历史消息仍按学校规则计量。
- 支持学校深度思考开关的模型默认发送 `thinking: true`。`/v1/models` 的 `supports_thinking` 与 `thinking_default` 返回当前能力和默认值；不支持开关的模型沿用学校行为。同步 DSH 模型后，支持的模型可选择 High / Off，当前默认学校模型会保存为 High。这里 High 对应学校的开启开关，不承诺独立的推理预算档位。
- 可用 `--no-thinking` 改为默认关闭。单次 OpenAI 请求可发送 `"thinking": false` 或 `"reasoning_effort": "none"`，Anthropic 请求可发送 `"thinking": {"type": "disabled"}`。学校返回的独立思考字段会按协议转发，工具动作仍只从正式回复中解析。

## 已知范围

### 上下文占用与自动压缩

DSH 同步后的学校模型采用 **524,288 token（512K，约 0.5M）本地工作预算**，它是可调整的预算，不是已验证的学校硬上限。学校目录原始的 `maxToken` 字段不会直接当作已验证上下文容量。启动时可用 `--context-window` 调整预算，随后重新同步 DSH 模型。

同步会为学校模型补充自动压缩策略：约 70% 时触发（默认预算下为 367,001 token），额外预留 16,384 token，近期内容保留比例为 20%，摘要输出上限为 8,192 token。已有的自定义策略和其他提供商保持原有设置。DSH 会把较早的历史替换为摘要，再继续任务；也可在空闲时用 `/compact` 手动压缩。摘要可能遗漏细节，重要事项应另存文件。

桥接会回传包含系统说明、历史、工具定义和结果的输入用量，避免输入恒为 0。能取得上游有效用量时采用它，未取得时按中英文内容估算；`schoolapi_usage` 标明来源。估算适用于占用与压缩决策，不是学校计费记录。`/v1/messages/count_tokens` 使用相同估算方法。带本地密钥访问 `GET /context`，或双击 `check-api.bat`，可查看预算、建议阈值及各模型最近一次请求的用量。旧请求日志中的 0 不会追溯修改，新请求会更新占用。

翻译通道每次只发送当次选段，不累计研究对话历史，通常不需要会话压缩。自动压缩和截断不同；对话中的单个超大工具结果、系统提示或单条消息仍可能超出限制，不能保证任何输入都可压缩成功。

### 其他范围

- `/v1/models` 返回学校完整目录；出现在目录里不代表该模型当前一定可用。
- 当前不实现图片生成接口，图片生成模型不会同步为 DSH 命令行 Agent。
- 对完整空回复最多尝试三次。持续无输出、上游中断或截断会报错；模型发出完整动作请求后才交给客户端执行。
- 工具可用时，会完整接收本轮回复再解析操作，避免说明文字与 JSON 被流式切片拆开时漏掉调用；执行约定同时附在当前输入或实际结果末尾。不会因模型只说计划而自动插入“请继续”或补问。
- 学校请求遵循网页协议：`messages` 仅放历史，`chatInfo` 放本轮完整输入或操作结果，不重复提交本轮，也不截成 200 字。最终 assistant 预填充不受学校接口支持，会明确拒绝。
- 兼容 Kimi 返回的原生 `<|open|>tools` 动作帧，仅转换完整且属于本轮已声明操作的请求；有残缺、混入示例或未知操作时整批报错，不执行半批。同一回复中完全相同的同名 `subagent` 创建请求合并为一次，冲突创建报错；普通读取、命令不做去重。
- 已在国产 DeepSeek、Qwen、Kimi 上跑通普通回复和 DSH SDK 命令往返，并在完整 DSH 桌面验证 DeepSeek 与 Qwen 切换后执行命令。GLM 在该轮实测中超时，未标为可用。学校后端或模型调整后应重新验证。
- 网页后端、登录页面或 DSH 配置格式变化时可能需要更新此桥接。

### 读取本地 Obsidian 知识库

首次使用建议给出真实库路径。例如在 DSH 中发送：

> 读取本机 Obsidian 知识库 D:\path\to\vault，先读取入口笔记，再根据实际内容概括结构。只读，不要修改文件。

部分电脑的 Markdown 知识库没有 `obsidian.json` 或 `.obsidian` 配置，自动寻找 Obsidian 设置可能找不到它；给出库路径后即可直接读取已有笔记。0.1.1 已用学校 Kimi 在完整 DSH 桌面实际读取本地入口笔记，核对了工具返回内容与最终回答中的引用。该验收针对明确的库路径，未声称所有未指定路径的知识库都能自动定位。

详见 [VALIDATION.md](VALIDATION.md)。

0.1.2 进一步用学校 Kimi 在真实 DSH 中完成代表性笔记阅读、总结写入、原文审校与回读，默认启用支持模型的深度思考。总结写入新文件；首次使用时请在任务里明确允许写入的目录和范围。

## 开发与测试

```powershell
uv sync --locked
uv run --locked python -m pytest -q

# 包括使用本地模拟上游的真实 DSH SDK 集成测试
uv run --locked --group integration python -m pytest -q
```

自动测试不使用学校账号或真实学校模型。GitHub Actions 工作流已包含 Windows 测试，上传仓库后运行。

目录结构：

```text
schoolapi.py             API 入口
server/                  登录、协议转换、流式回复和核心测试
sync_dsh.py              可配置 DSH 目录的模型同步
check_api.py             API 与模型检查
verify-dsh.py            真实 DSH 命令往返检查
tests/                  配置同步回归测试
pyproject.toml / uv.lock 依赖声明与版本锁定
.github/workflows/       GitHub 测试配置
```

本仓库采用 MIT License。上游与修改说明见 [NOTICE.md](NOTICE.md)。
