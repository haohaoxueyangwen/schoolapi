## SchoolAPI Bridge 0.3.0

聊天和划词翻译可以同时运行。DSH 继续使用学校的对话模型，划词使用单独的 DeepSeek Flash 会话并关闭思考。

- 改进流式解析和长文本用量统计。学校已返回用量时，网关直接使用这些数据。
- 完整接收并校验工具调用。遇到中断或结果不明时报告失败，避免自动重复执行。
- DSH 压缩后，网关将摘要和近期历史带入新的学校会话。模型同步保留仍然有效的选择。
- 新增后台服务管理和本机诊断。运行 `uv run --locked python check_api.py --offline`，可分别查看聊天与划词的排队时间、首段正文时间和总耗时。
- Windows 使用当前用户的 DPAPI 保护默认登录资料和网关主密钥。

### 从 0.1.x 升级

等当前任务结束，关闭旧版服务窗口，把新版 ZIP 解压至独立目录。依次运行 `start-schoolapi.bat`、`check-api.bat` 和 `sync-models.bat`。本机密钥已改为按用户生成，请重新同步 DSH。其他客户端需要更新密钥，读取方法见[使用指南](https://github.com/haohaoxueyangwen/schoolapi/blob/v0.3.0/bridge/README.md#接口与客户端)。

[验收记录](https://github.com/haohaoxueyangwen/schoolapi/blob/v0.3.0/bridge/VALIDATION.md) · [SHA-256 校验文件](https://github.com/haohaoxueyangwen/schoolapi/releases/download/v0.3.0/schoolapi-bridge-0.3.0.zip.sha256)
