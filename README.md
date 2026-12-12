# SchoolAPI Bridge 0.3.0

在本机通过 OpenAI Responses 和 Chat Completions 接入上海科技大学 GenAI 网页模型。DSH 可以切换学校模型，在客户端授权范围内执行命令、读取文件和写入笔记。划词翻译单独使用学校 DeepSeek Flash。

[下载 0.3.0 源码包](https://github.com/haohaoxueyangwen/schoolapi/raw/refs/heads/main/releases/schoolapi-bridge-0.3.0.zip) · [更新说明](releases/RELEASE_NOTES.md) · [完整使用指南](bridge/README.md) · [验收记录](bridge/VALIDATION.md) · [GitHub Actions](https://github.com/haohaoxueyangwen/schoolapi/actions/workflows/schoolapi-bridge.yml)

## Windows 快速开始

1. 安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，下载并解压[源码包](releases/)。如果使用仓库克隆，打开 [bridge/](bridge/) 目录。
2. 双击 `start-schoolapi.bat` 启动后台服务。已有学校凭据时自动复用，首次配置在本机窗口输入 `账号@密码`。
3. 双击 `check-api.bat` 确认服务就绪并查看学校模型。需要人工验证时，运行 `relogin.bat`。
4. 双击 `sync-models.bat` 并选择 DSH 数据目录。同步程序会更新学校模型和本地密钥，移除旧学校和 ScholarFlow 路由。需要保留 ScholarFlow 时，请先看[同步选项](bridge/README.md#windows-快速开始)。

**从 0.1.x 升级**时，先等当前任务完成并关闭旧版服务窗口，再将新版解压到新目录，按上面的步骤重新同步 DSH。本地密钥现按用户生成，其他客户端请按 [Python 示例](bridge/README.md#接口与客户端) 读取新密钥。

## 客户端地址

| 用途 | 客户端 Base URL | 请求 |
| --- | --- | --- |
| DSH / OpenAI Responses | `http://127.0.0.1:5000/v1` | `POST /v1/responses` |
| Chat Completions | `http://127.0.0.1:5000/v1` | `POST /v1/chat/completions` |
| 划词翻译 | `http://127.0.0.1:5000/translation/v1` | `POST /translation/v1/chat/completions` |

使用 `GET /v1/models` 查看学校当前开放的对话模型。除 `GET /health` 外，接口需要本机密钥。

## 对话、划词和压缩

- 新对话使用新的学校会话。继续对话与回传工具结果时，网关复用对应的会话。
- 日常聊天默认启用模型支持的思考模式。划词只提交当前选段，关闭思考。聊天与划词可以并行，各自按顺序执行。
- DSH 生成压缩摘要后，网关把摘要和近期消息带到新的学校会话。本地预算为 524,288 token，压缩阈值按模型策略确定。学校实际输入上限尚未确认。

## 定位连接问题

在源码包目录运行 `uv run --locked python check_api.py --offline`，查看本机排队时间、首段正文耗时和请求结果。这项检查不消耗学校额度。需要验证真实调用时，运行 `uv run --locked python check_api.py --chat deepseek-pro`。

网关会在学校登录过期后尝试续登。若生成中断，先核实已经执行的工具和文件变更，避免重复操作。详见[诊断与故障处理](bridge/README.md#判断慢在哪里)。

## 登录数据与反馈

学校凭据和会话保存在本机用户目录。桥接会将客户端提交的本轮输入、上下文及必要的工具结果发给学校模型。若使用文件读取工具，发送范围取决于客户端提供的内容和权限。

提交问题时，请提供版本、模型和已脱敏的错误码。公开发布流程会扫描已跟踪源码，并检查 ZIP 中的每一项是否与源码一致。 [检查脚本](scripts/verify_public_release.py)

早期管理器仍在仓库中供参考。当前使用说明见 [bridge/README.md](bridge/README.md)，旧管理器说明见 [归档文档](docs/legacy-genai-stack.md)。

采用 MIT 许可证。SchoolAPI Bridge 是独立项目。 [许可证及上游署名](bridge/NOTICE.md)
