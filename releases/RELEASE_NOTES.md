SchoolAPI Bridge 0.1.7

通过本机 OpenAI Chat Completions / Anthropic Messages API 使用上海科技大学 GenAI 网页模型，并由 DSH 执行本地工具。

- 复用本机登录凭据，学校模型列表动态同步。
- 修正本轮输入重复、200 字截断和 Kimi 原生动作帧漏解析。
- 单请求按顺序排队，学校路由流式等待 15 分钟。
- 支持思考的模型默认开启；翻译专用通道固定 DeepSeek Flash、关闭思考并持久复用独立会话。
- 默认本地上下文预算 524,288 token（约 0.5M），约 70% 时压缩；学校端硬上限尚未验证。
- 本机 122 项测试通过；GitHub 发布流程会先重新运行测试并核对源码包校验和。

解压源码包后安装 uv，双击 start-schoolapi.bat；首次填写账号@密码。凭据仅保存在本机，本发行包不包含任何学校账号、密码、会话记录或私人笔记。

接口：
- DSH / Anthropic：http://127.0.0.1:5000
- OpenAI：http://127.0.0.1:5000/v1
- 翻译：http://127.0.0.1:5000/translation/v1
- 默认本地密钥：local-proxy

详细使用方法和已验证范围见源码包内 README.md 与 VALIDATION.md。
