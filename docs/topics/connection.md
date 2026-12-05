# 登录与连接

## 先做什么

远程操作直接调用目标工具：自动复用连接或按需登录，无需先查状态；公开 connect 已移除。需要当前路径/配置用 `get_guide(topic='workspace')`，完整名录和维护路径显式 verbose=true。未配置名录不能执行，不补 roots。

- `connection_query(action='status')`：仅查本地 socket/登录锁，无网络、不登录；socket 存在不保证链路正常。默认选中服务器，`all=true` 查全部，`verbose=true` 查端点等详情。
- `connection_query(action='diagnose')`：不弹窗，无连接测 SSH 端口，有连接只读检查链路；可传 timeout_sec。网络/VPN/端口故障不当密码错误。
- 无法弹窗、需要提前登录或工具连接失败：把工具返回的完整绝对命令交给用户在 WSL 终端执行，例如 `bash <工具目录>/scripts/connect.sh <服务器名>`；不索要密码或捕获窗口输出。

目标工具未连接时先测端口，可达才请求独立登录窗口。密码只由用户输入；失败窗口按 R 手动重试或 Enter 关闭，不自动循环。login_incomplete 表示窗口结束但未连接（可能认证失败/取消），login_nostart 表示一直未开始连接。完成现有登录窗口后，仅确认原操作未执行才重试，不重复开窗。

MCP 启动、指南及 connection_query 的 status/diagnose 分支不请求密码；写保护先于登录。SSH 故障与命令非零退出分开处理，普通命令错误不重新登录。超时、断线可能已执行，先查任务/日志/文件，不自动重跑。

## 服务器与共享连接

服务器选择：显式 server > REMOTE_WS_SERVER > DEFAULT_SERVER，可省略 srv- 前缀；无效值报错，不静默回退。名录在外部 ssh_config，不代表已配置；v3 每台独立 roots/Conda，只读所选配置。环境摘要见 environment，配置权限/版本历史见 maintenance。指南只读、无网络，不代替诊断。

同一工具目录和本地 UID 的项目共享 socket/登录锁，不由单个任务关闭；`Connect.cmd` 的 -Close/--close 同样影响全部接入项目，只能用户显式决定。Windows 可双击 Connect.cmd 或使用 `Connect.cmd -Server <服务器名>`。

断网/VPN、休眠、WSL/Windows/服务器重启或人为关闭均可能断连；仅关闭 AI/MCP 客户端通常保留 master，前提是 WSL/SSH 仍运行。强制密码认证的服务器建议在外部 `~/.config/remote-ws/ssh_config` 末尾追加 `Host srv-*` 原生心跳与复用策略（如 `ControlMaster auto`、`ControlPersist yes` 或 `12h`、`ServerAliveInterval 30`、`ServerAliveCountMax 3`、`TCPKeepAlive yes`），并可启用 MCP 内置后台保活（`REMOTE_WS_KEEPALIVE_SEC`，仅对已登录服务器静默刷新计时并清理死 socket，不触碰未登录机器、不弹窗）。保活不代替用户登录，不改真实配置或主机密钥记录；连接生命周期、心跳与保活细节见 maintenance。

工具不出现先查用户级 MCP/插件注册的入口路径与启用状态，必要时新建对话或重载客户端；业务项目不要求单独配置 MCP。用户级插件对所有项目全局可见，支持按工具配置 eager/lazy。默认不设置 REMOTE_WS_TASK，所有项目共享 default 下载池；显式 TASK 只用于特殊隔离，详见 downloads/maintenance。action 显式必填，status 不接受 timeout_sec，diagnose 不接受 all/verbose；完整参数矩阵见 maintenance。
