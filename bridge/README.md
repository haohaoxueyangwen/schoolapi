# SchoolAPI Bridge 0.3.0

为上海科技大学 GenAI 网页账户提供本机 OpenAI Responses 和 Chat Completions 接口。DSH 可以选择学校开放的对话模型，按客户端权限执行命令、读取文件和写入笔记。普通对话默认使用模型支持的思考模式，划词使用独立的 DeepSeek Flash 会话。

## Windows 快速开始

1. 安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，解压源码包。运行 `start-schoolapi.bat`。第一次在本机窗口输入学校账号和密码，格式为 `账号@密码`。已有凭据时直接复用。
2. 运行 `check-api.bat` 检查服务、账号和模型目录。需要人工验证时，用 `relogin.bat` 在学校登录页完成。换密码用 `update-login.bat`。
3. 运行 `sync-models.bat`，选择已有 DSH 数据目录。它应包含 `profiles/desktop/cordis.patch.yml` 和 `.credentials.yaml`。以后可在 DSH 菜单切换学校模型。若桌面尚未加载新配置，请在当前任务结束后重新打开 DSH。

批处理脚本采用学校专用配置，更新 `school-web`，移除旧的 ScholarFlow 和旧学校路由，将默认模型和压缩摘要设为学校服务，保留已选的有效学校模型。其他提供商和无关密钥保持原样。需要保留旧 ScholarFlow 路由时，可直接运行 `uv run --locked python sync_dsh.py --choose-home`。同步前可加 `--dry-run` 预检。配置变更会备份桌面配置，凭据文件只在内存中用于本次回滚。

网关默认仅监听 `127.0.0.1:5000`。启动程序在后台运行，重复启动会检查版本并复用实例。工作进程异常退出后会限次重启。独立源码包没有安装系统自启项。接入自有启动器时，在启动客户端前调用下表的启动命令。本机 ScholarFlow 桌面集成位于其独立项目中。

| 操作 | 源码包目录内的命令 |
| --- | --- |
| 启动并等待服务存活 | `uv run --locked python server/service.py ensure` |
| 停止本入口托管的实例 | `uv run --locked python server/service.py stop` |
| 只看本机排队、耗时和缓存 | `uv run --locked python check_api.py --offline` |
| 查看模型与状态 | `uv run --locked python check_api.py` |
| 真实调用学校 DeepSeek | `uv run --locked python check_api.py --chat deepseek-pro` |
| 运行离线测试 | `uv run --locked --group integration python -m pytest -q` |
| 验证一次 PowerShell 命令和结果 | `uv run --locked --group integration python verify-dsh.py --model deepseek-pro` |
| 用临时文件测试读取、写总结、回读 | `uv run --locked --group integration python verify-dsh.py --model deepseek-pro --notes` |

真实生成及 DSH 验证会消耗学校额度。停止前请确认 `GET /health` 中没有运行或排队的任务。升级版本时先用旧包停止其托管的进程，再启动新包。遇到其他程序占用端口时不会终止它。

## 接口与客户端

| 用途 | 路径 | 约定 |
| --- | --- | --- |
| DSH | `POST /v1/responses` | 支持文本、流式输出、函数工具和结果回传 |
| 兼容客户端 | `POST /v1/chat/completions` | 支持文本、流式输出和函数工具 |
| 对话模型 | `GET /v1/models` | 目录来自学校。图像模型不进入 DSH 菜单 |
| 划词翻译 | `POST /translation/v1/chat/completions` | 一个选段，可有一条系统指令。拒绝额外历史和工具 |
| 检查翻译会话 | `GET /translation/session` | 固定学校 `deepseek-pro`，关闭思考 |
| 新建翻译会话 | `POST /translation/reset` | 仅更换翻译会话 |
| 进程存活 | `GET /health` | 返回服务名、版本和两路队列，无需密钥 |
| 服务就绪 | `GET /ready` | 核验登录和目录，使用缓存，不触发生成 |
| 本机诊断 | `GET /diagnostics` | 需要本地密钥，返回活动请求、最近 50 条记录和缓存占用 |
| 上下文用量 | `GET /context?model=Kimi-k3` | 返回预算、策略来源和按会话分开的用量 |

客户端基础地址为 `http://127.0.0.1:5000/v1`。翻译客户端使用 `http://127.0.0.1:5000/translation/v1`。除存活检查外，均使用当前用户的本地密钥。DSH 同步脚本自动配置密钥。Python 客户端可以从解压后的源码包目录读取它。

```python
from server.auth.local_store import local_key
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:5000/v1", api_key=local_key())
result = client.responses.create(
    model="deepseek-pro", input="解释什么是色散。",
    metadata={"schoolapi_session_id": "optics-01"},
)
print(result.output_text)
```

学校模型列表可能变化。此次验证中 `deepseek-pro` 对应 DeepSeek V4.1 Flash。只对学校声明支持思考的模型发送开关。普通任务与划词各自串行，两路可以同时运行，各自默认留一秒间隔。划词只提交当前选段，翻译会话标识会持久保存。学校服务端的会话保留规则由学校决定。

## 会话与压缩

- 新会话使用新的稳定标识。可用 `X-SchoolAPI-Session-ID`、`metadata.schoolapi_session_id` 或 `prompt_cache_key`。没有标识且没有上轮响应 ID 的 Responses 请求各自建立新会话。
- DSH 负责生成摘要。网关识别 DSH 的摘要消息，切换学校会话并保留新摘要及近期历史。对同一摘要重复发送完整历史时复用该会话。普通延续可使用 `previous_response_id`。
- 响应缓存限本进程，至多 64 条、1 小时、32 MiB。重启后如上轮 ID 已失效，客户端应带稳定标识和完整历史重新提交，或提供完整 DSH 摘要和待处理消息。保存已执行的工具结果，避免重复写入。
- 524,288 token 是本地预算，学校硬上限未知。阈值优先读取最近一次同步的 DSH 策略，缺省按 70% 和预留量计算。用量中的 `input_source` 区分学校数据与估算。压缩效果需要对照具体请求确认。

## 判断慢在哪里

在源码包目录运行 `uv run --locked python check_api.py --offline`。它只访问本机网关，无需学校续登，也不消耗生成额度。分别检查 `chat` 和 `translation` 下当前请求与最近三条结果。

- `queue` 是进入网关到获得执行机会的毫秒数。数值大时，先看同一路的排队和调用间隔。
- `first_text` 是进入网关到收到首段正文的毫秒数，包含排队、网络等待与模型思考。与 `queue` 相减可以估计出队后的等待时间。短横线表示尚未收到正文。
- `total` 是本次请求的总毫秒数。三个数字从同一起点计算，无需相加。

诊断记录仅驻留内存，重启清空。记录中没有提示词、译文、笔记正文或密钥。用于多轮对话的响应缓存另行管理。

## 失败处理与隐私

- 本机连接失败时先检查 `/health`。401 表示本地密钥未通过。503 需要区分学校登录和目录刷新失败。过期的模型缓存会标记 `stale`，同步程序拒绝用它覆盖桌面配置。
- 建连超时最多重试一次。读取等待默认 60 秒，实际开启思考时为 180 秒。返回只有思考、空正文、截断、非法参数或结果不明时报告失败，不自动补问。客户端收到心跳仅说明网关仍在等待。
- 模型能看到工具说明、提供给它的消息和必要执行结果。设备上的读写权限由 DSH 掌握。调用前请确认内容适合发送给学校，完成后核对工具结果和文件。
- Windows 使用当前用户的 DPAPI 保护默认的登录资料、访问令牌、统一认证缓存和网关主密钥。非 Windows 使用受限文件权限。DSH 客户端仍需保存一份本地连接密钥。不要发布用户配置、备份、浏览器资料、日志或私有笔记。
- 默认登录文件位于用户目录的 `.claude` 子目录。本机服务日志和密钥位于 Windows 的 `%LOCALAPPDATA%\SchoolAPI`。有效会话优先复用，遇到学校验证要求时仍需本人完成。请只使用本人有权使用的账户和额度。

查看 [验证范围](VALIDATION.md) 与 [来源和许可](NOTICE.md)。
