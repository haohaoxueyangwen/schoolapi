SchoolAPI Bridge 0.1.9

学校模型统一使用 OpenAI Responses，移除旧学校 Anthropic 路由与重复的 DeepSeek 专用路由。

- 全部学校对话模型同步到同一个“学校 GenAI（Responses）”列表，保留模型切换能力。
- 迁移默认模型与压缩策略，保留其他提供商和用户明确的思考档位；后续同步不再恢复 Anthropic。
- 默认启动仅注册 OpenAI 接口，DSH Base URL 为 http://127.0.0.1:5000/v1。
- 兼容 DSH High 思考请求的可选 encrypted_content 字段。学校没有密文时返回 null，不制造密文，也不接受外来加密思考回放。
- 真实 DSH 当前会话的 Kimi / DeepSeek 切换通过，学校 DeepSeek 与 Kimi 的实际命令执行和结果回传分别通过。
- 完整源码包 150 项测试通过；GitHub 发布前重新运行测试并核对 ZIP 校验和。
- 保留约 0.5M 本地上下文预算和独立 Flash 翻译通道。学校端实际上下文硬上限尚未验证。

安装 uv 后，双击 start-schoolapi.bat 启动，再双击 sync-models.bat 更新现有 DSH 配置。登录凭据、会话记录、私人笔记和虚拟环境不在发布包中。
