# SchoolAPI Bridge

把上海科技大学 GenAI 网页模型接到本机 API，在 DSH 中切换学校模型、继续对话，并使用客户端已有的文件和命令行工具。

[下载最新版](https://github.com/haohaoxueyangwen/schoolapi/releases/latest) · [完整使用指南](bridge/README.md) · [验收记录](bridge/VALIDATION.md) · [GitHub Actions](https://github.com/haohaoxueyangwen/schoolapi/actions/workflows/schoolapi-bridge.yml)

## Windows 快速开始

1. 安装 uv，下载并解压最新源码包。 [安装 uv](https://docs.astral.sh/uv/getting-started/installation/) · [下载源码包](https://github.com/haohaoxueyangwen/schoolapi/releases/latest)
2. 双击 `start-schoolapi.bat`。首次在本机输入框填写 `账号@密码`，让服务窗口保持运行。需要验证码时，在学校登录页完成验证。
3. 双击 `sync-models.bat`，选择 DSH 数据目录。在 DSH 的「学校 GenAI（Responses）」下选择模型。克隆仓库时，启动和同步脚本都在 [bridge/](bridge/)。

如果要手动配置客户端，请填写以下地址。本机默认密钥是 **`local-proxy`**。

| 用途 | 客户端 Base URL | 请求 |
| --- | --- | --- |
| DSH / OpenAI Responses | `http://127.0.0.1:5000/v1` | `POST /v1/responses` |
| Chat Completions | `http://127.0.0.1:5000/v1` | `POST /v1/chat/completions` |
| 划词翻译 | `http://127.0.0.1:5000/translation/v1` | `POST /translation/v1/chat/completions` |

通过 `GET /v1/models` 查看学校当前可选模型。需要 SDK 示例时可直接查看 [Responses API 指南](bridge/README.md#responses-api)。

## 对话、续登和压缩

- 本地新对话首次发消息时分配新的学校会话。继续旧对话和回传工具结果时复用对应会话。
- 平时聊天默认开启模型支持的思考模式。划词翻译使用独立的学校 DeepSeek Flash 会话，只送当次选段并关闭思考。
- 学校访问令牌过期时先尝试复用已登录的统一认证会话。学校要求验证码时，按学校页面提示完成验证。也可以双击 `relogin.bat`。
- DSH 的默认本地工作预算为 524,288 token。自动压缩约在 70% 时触发，也可输入 `/compact`。压缩用摘要替换旧上下文，同一个学校会话可继续使用。学校端输入上限以模型实际表现为准。

## 登录数据与反馈

学校凭据和会话保存在本机用户目录。桥接会将客户端提交的本轮输入、上下文及必要的工具结果发给学校模型。若使用文件读取工具，发送范围取决于客户端提供的内容和权限。

提交问题时，请提供版本、模型和已脱敏的错误码。公开发布流程会扫描已跟踪源码，并检查 ZIP 中的每一项是否与源码一致。 [检查脚本](scripts/verify_public_release.py)

早期管理器仍在仓库中供参考。当前使用说明见 [bridge/README.md](bridge/README.md)，旧管理器说明见 [归档文档](docs/legacy-genai-stack.md)。

采用 MIT 许可证。SchoolAPI Bridge 是独立项目。 [许可证及上游署名](bridge/NOTICE.md)
