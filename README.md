# SchoolAPI Bridge

把上海科技大学 GenAI 网页模型接入本机 API，在 DSH 等客户端或代码中自动调用，并保留由客户端执行文件读取、命令行等工具的能力。

**当前版本：0.1.11** · [下载最新版](https://github.com/haohaoxueyangwen/schoolapi/releases/latest) · [完整使用文档](bridge/README.md) · [验收记录](bridge/VALIDATION.md) · [自动测试](https://github.com/haohaoxueyangwen/schoolapi/actions/workflows/schoolapi-bridge.yml)

## 可以做什么

- **统一使用 Responses**：DSH 的学校模型全部通过 OpenAI Responses 调用，同时提供 Chat Completions 与翻译通道。
- **客户端执行工具**：把学校模型的动作请求转换为标准调用，由 DSH 或你的程序按自身权限执行，再自动回传结果。
- **学校模型切换**：动态读取学校模型目录，每次请求使用 `model` 指定模型。
- **按本地对话隔离**：DSH 新对话首次发消息时创建学校会话，继续旧对话与工具回传复用对应会话；翻译继续使用自己的专用会话。
- **自动续登**：优先复用学校统一认证会话，再使用保存的账号密码；正常续登不打开网页，学校要求验证码时才需完成一次验证。
- **思考与翻译**：支持思考开关的模型默认开启；翻译专用通道固定 DeepSeek Flash、关闭思考，复用独立会话。
- **约 0.5M 本地上下文预算**：默认 524,288 token，约 70% 时由 DSH 自动压缩；学校端实际硬上限尚未验证。

```mermaid
flowchart LR
    A[DSH / SDK / 兼容客户端] --> B[SchoolAPI Bridge]
    B --> C[学校 GenAI 网页后端]
    C --> B
    B --> A
    A --> D[本机文件与命令行]
```

## 三步开始

1. 从 [Releases](https://github.com/haohaoxueyangwen/schoolapi/releases/latest) 下载 `schoolapi-bridge-0.1.11.zip` 并解压，安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)。
2. 双击解压目录内的 `start-schoolapi.bat`，首次填写 `账号@密码`，保持服务运行。
3. 在客户端填写下面的地址和密钥。DSH 选择 OpenAI Responses，然后双击 `sync-models.bat`。学校全部对话模型会出现在同一个“学校 GenAI（Responses）”列表中，原来的学校 Anthropic 路由与重复的 DeepSeek 路由会被替换、移除。

克隆仓库开发时使用 **`bridge/` 目录**，运行其中的 `start-schoolapi.bat` 或 `uv run --locked schoolapi.py --login-window --api-key local-proxy`。

## API 接入

| 用途 | 客户端 Base URL | 完整请求地址 |
| --- | --- | --- |
| OpenAI Responses / DSH | `http://127.0.0.1:5000/v1` | `POST /v1/responses` |
| OpenAI Chat Completions | `http://127.0.0.1:5000/v1` | `POST /v1/chat/completions` |
| 翻译专用 Chat Completions | `http://127.0.0.1:5000/translation/v1` | `POST /translation/v1/chat/completions` |

默认本地 API Key 为 **`local-proxy`**。模型列表：`GET /v1/models`。例如学校 DeepSeek 的 ID 为 `deepseek-pro`，Kimi 为 `Kimi-k3`，Qwen 为 `qwen-instruct`；以实际返回值为准。

### Responses API 示例

使用 OpenAI Python SDK，将 `base_url` 指向本机服务：

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:5000/v1", api_key="local-proxy")
response = client.responses.create(
    model="deepseek-pro",
    input="用一句话解释波前传感。",
    reasoning={"effort": "none"},
)
print(response.output_text)
```

支持文本 `input`、`instructions`、`stream=True`、函数工具、`function_call_output` 和 `previous_response_id` 续接。模型返回 `function_call` 时，由客户端执行，并带相同 `call_id` 回传结果；桥接服务本身不执行命令。

Responses 历史仅缓存在当前 API 进程的内存中，最多 64 条、总计 32 MiB、保留一小时；重启、到期或淘汰后，应重发完整历史。设置 `store=False` 可关闭这份本地缓存。图片/音频输入、托管工具、WebSocket、后台任务和加密思考回放尚未实现；这不是全部 OpenAI 功能的完整替代。详情见[接口说明](bridge/README.md#responses-api)。

## 验证运行状态

启动服务后，在解压目录或仓库的 `bridge/` 目录运行：

```powershell
# 检查服务、登录及学校模型目录，不请求模型生成
uv run --locked check_api.py

# 生成一次真实学校 DeepSeek 回复，会使用学校额度
uv run --locked check_api.py --chat deepseek-pro

# 经 DSH SDK 实际运行一次六位随机数命令并核对结果
uv run verify-dsh.py --model deepseek-pro
```

`GET /health` 查看服务与队列；`GET /context`（带本地密钥）查看工作预算、建议压缩阈值和最近用量。桥接对学校端保持单请求、按顺序排队，生成期间不要关闭服务。

## 已验证范围

- 已用学校国产模型完成普通回复与命令行往返，并用学校 Kimi 完成真实知识库代表性读取、总结、写入与回读。
- Responses 使用官方 OpenAI SDK 验证普通/流式输出、函数工具结果往返，以及存取和删除本地响应缓存。
- 模型目录出现某个模型，不代表它当前一定可用；GLM 曾出现超时，图片生成接口尚未实现。
- 全库批量阅读未全部验收通过，不能把代表性读取描述为已读完整知识库。
- 发布包不包含账号、密码、学校会话、私人笔记或虚拟环境。完整边界见 [VALIDATION.md](bridge/VALIDATION.md)。

## 项目目录

| 位置 | 内容 |
| --- | --- |
| [`bridge/`](bridge/) | 当前独立桥接源码、启动入口和依赖锁定 |
| [`bridge/README.md`](bridge/README.md) | 登录、DSH 同步、Responses、翻译及上下文配置 |
| [`releases/`](releases/) | 当前源码 ZIP、校验和与版本说明 |
| [`docs/legacy-genai-stack.md`](docs/legacy-genai-stack.md) | 旧版 GenAI Stack 管理器文档归档 |

启动入口默认仅注册 OpenAI 接口，后续同步模型不会重新启用学校 Anthropic 路由。

采用 MIT License；上游项目与版权说明见 [NOTICE.md](bridge/NOTICE.md)。本项目是独立桥接，不表示学校或模型提供方为其提供官方支持。
