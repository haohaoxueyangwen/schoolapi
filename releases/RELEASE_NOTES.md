SchoolAPI Bridge 0.1.8

新增 OpenAI Responses 接口，并重写项目首页；旧版 GenAI Stack 管理器文档移至 docs/legacy-genai-stack.md。

- POST /v1/responses：文本输入、instructions、普通及流式输出、思考内容、用量统计。
- 客户端函数工具：function_call / function_call_output，支持完整历史或 previous_response_id 续接。参数按 JSON Schema 在本地整批验证后才发布；失败明确报错，不自动补问。
- GET /v1/responses/{id} 和 DELETE /v1/responses/{id}：响应缓存仅在当前 API 进程内存中，受条数、字节和一小时期限限制，重启后需重发历史；可用 store:false 关闭缓存。
- 官方 OpenAI SDK 普通/流式命令往返通过；真实学校 Kimi 也完成一次命令读取测试笔记、回传结果并流式总结，准确引用预先未告知的随机标记。
- 完整源码包本机 147 项测试通过；发布流程会在 GitHub 再次测试并核对 ZIP 校验和。
- 继续提供 Chat Completions、Anthropic Messages、独立 DeepSeek Flash 翻译通道和约 0.5M 本地上下文预算。

Responses 当前覆盖文本和客户端函数工具；图片/音频输入、托管工具、WebSocket、后台任务、Conversations、结构化输出与加密思考回放尚未实现。学校端上下文硬上限未验证。

解压源码包并安装 uv，双击 start-schoolapi.bat；首次填写账号@密码。包内不含学校登录凭据、会话记录、私人笔记或虚拟环境。

Base URL：http://127.0.0.1:5000/v1
默认本地密钥：local-proxy
模型 ID：以 GET /v1/models 为准。
