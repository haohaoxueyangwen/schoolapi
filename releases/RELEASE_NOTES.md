SchoolAPI Bridge 0.1.11

本地新对话对应学校新会话：DSH 首次发送新对话内容时建立独立学校会话，后续消息与工具结果复用对应会话。

- 自动读取 DSH 提供的会话标识，无需修改 DSH；切回旧对话、工具回传和上下文压缩均保持原映射，API 重启后同一标识仍对应同一学校会话。
- 相同的第一句话也不会使两个本地对话共用学校会话，不再把普通 Responses 请求全部放进同一个全局学校会话。
- 其他客户端可用 X-SchoolAPI-Session-ID 请求头、metadata.schoolapi_session_id 或 prompt_cache_key 指定会话。previous_response_id 继承原学校会话，跨会话混用会在生成前拒绝。
- 未提供会话标识和 previous_response_id 的独立 Responses 请求各自创建会话。Chat Completions 的旧默认会话保留，同时支持显式会话标识。
- 实际 DSH SDK 与学校 DeepSeek 完成 A、B、A 三轮，确认两个新会话分离，返回 A 后复用 A 并正确返回先前记录的随机标记。翻译专用学校会话 ID 和关闭思考设置均保持不变。
- 完整源码包 179 项测试通过，包含真实 SDK 的会话切换与原有工具往返、Responses、自动续登回归检查。
- 保留自动续登、学校模型切换、约 0.5M 本地工作预算及独立的 Flash 翻译会话。

登录凭据、Cookie、会话记录、私人笔记和虚拟环境均不随源码包发布。安装 uv 后双击 start-schoolapi.bat；已配置的 DSH 无需更换地址或本地密钥。
