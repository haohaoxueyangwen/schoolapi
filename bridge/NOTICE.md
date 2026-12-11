# 来源与许可

本包整理自用户本机的 schoolapi / GenAI Stack 项目，保留其中 `genai2api` 后端并加入自动桥接、登录凭据复用、DSH 工具协议适配、模型同步和验证脚本。

GenAI 网页代理的上游项目：

- https://github.com/ShanghaitechGeekPie/GenAI2OpenAI
- https://github.com/HeZeBang/GenAI2OpenAI

原有代码的 MIT 许可与版权声明保留在根目录 `LICENSE` 及 `server/LICENSE`。

DSH 同步脚本遵循已安装 DSH 的配置结构和写锁格式，Python 实现使用 `<文件>.lock` 的进程 ID 记录协调写入。没有打包 DSH 本身，DSH SDK 由可选依赖单独安装。

SchoolAPI Bridge 是独立桥接项目，不表示学校或模型提供方为此项目提供官方支持。
