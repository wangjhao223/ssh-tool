# AGENTS.md

本目录是 wjh 的共享工具安装目录，运行时只读，不是业务工作区。本地是 WSL，不是服务器；远程操作只用 remote-ws MCP，不用本地 Bash 代替。

当前为 0.22.0，仅公开 14 工具：`get_guide`、`connection_query`、`resource_query`、`exec`、`job_query`、`job_control`、`file_query`、`workspace_write`、`download_query`、`download_control`、`upload_query`、`upload_control`、`shell_query`、`shell_control`（含 MCP 标准只读/写 `annotations` 与并发请求派发）；旧公开名不注册，也不是隐藏别名。v3 配置中全局文件只选择默认服务器，每台服务器独立提供完整 roots/Conda，不共享或继承执行配置。

## 操作与安全

- 直接调用目标工具，自动按需登录。GPU 前查 `resource_query(resource='gpus')`，选空闲卡；查询不是预留。
- 密码只由用户在 SSH 窗口/终端输入，不索要、读取、保存或捕获窗口输出。连接失败将工具返回的绝对连接命令原样交给用户；网络错误不当密码错误。
- 不读写其他用户在 `/home`、`/data` 下的目录。写入仅限所选服务器获授权的 `CODE_ROOT`、`DATA_ROOT`、`/tmp`、`/var/tmp`、`/dev/shm`，项目 env 不扩大 roots；脚本运行期写出同样受限。越界先说明并获明确同意，才同参加 `confirmed=true`；文件专用工具不支持绕过。
- 代码放 `CODE_ROOT/<项目>`，大文件/结果/日志放 `DATA_ROOT/<项目>`。用 `conda_env` 选择已有环境，不手动 activate；缺依赖报告，不在服务器安装组件、依赖或本工具脚本。
- 名录/本地说明不等于已配置或实时状态；未配置不补 roots、不直接执行。

## 隔离与不确定性

- 用户级 MCP / 插件一次注册、对所有项目全局可见，业务项目不要求单独配置 MCP；支持客户端按需配置 eager/lazy 工具加载。默认不设置 `REMOTE_WS_TASK`，所有项目共享 `default` 下载记录/目录；显式 TASK 仅用于特殊隔离，不改 `~/.ssh/config`。预计超过 30–60 秒的命令或长任务优先用 `job_control`，显式或项目默认 `project` 限定启动/查询/停止，日志在 `DATA_ROOT/<project>/logs`；停止核对身份，不猜 PID。
- 下载锁按每个下载 UUID 独立，同 TASK 可并行；记录/目录按池隔离，禁止跨池查询或控制，共享池操作先核对归属。取消/续传只接受完整下载 ID；不覆盖目标，SHA-256 校验后才发布，取消用 pidfd 并保留部分文件，续传只手动进行且沿用服务器/roots 快照，`completed` 才完成。共享 SSH 不由单个业务任务关闭。
- 超时、断线、部分执行报错后先查任务/日志/文件，禁止自动重跑、重写或重复停止。参数错误先修正；短 diff 不代替功能验证。

## 本地维护

所有本地 Python 调用用 `-B`；Shell/PowerShell 调用连接 CLI 也须显式 `python3 -B`。不得遗留缓存、读取密钥、擅改真实配置或创建优化备份。

操作入口：`get_guide()`；当前上下文：`workspace`；配置、内部职责、协议、测试与发布：`get_guide(topic='maintenance')`。只读离线查询不登录；environment 默认摘要不加载单机正文，`verbose=true` 才按需展开，续读保持该参数。改动约定同步对应指南；导航见 `mcp/guide.md`。
