# 维护参考（按需阅读）

操作优先见 connection/files/jobs/shell/downloads/uploads/environment；此处集中内部职责、参数矩阵、配置历史、协议与验收。共享安装运行时只读，0.22.0 仅公开 14 工具（含 MCP 标准 `annotations` 与远端调用并发派发），使用 v3 独立服务器配置；不创建或保留优化备份，不读取或修改真实配置。

## 0.22.0 输出默认值与展开

默认摘要不代表功能删除；显式预算/详情能力保留。以下是运行时默认值，工具 schema 不重复输出默认值/范围：

- exec：max_output_chars=2000，最大 30000；job_query tail：lines=10、max_chars=2000，过滤上下文 context_lines=2。
- file_query list：limit=25、compact=true（紧凑 index 行，compact=false 恢复 entries）；read：max_lines=100、max_chars=3000、compact=true；outline：max_chars=2500（最大 20000）、include_sha256=false；workspace_write edit：include_diff=false，显式 true 查短 diff，差异预算 max_chars=1000。
- file_query search：limit=8、context_lines=0、max_chars=1800；include_sha256=false、files_only=false（true 仅返回命中文件与行号）；queries（1–6 项，与 query 互斥）单遍扫描去重并返回 matched_queries；skipped 仅保留非零项。
- file_query project：depth=2、limit=60、max_chars=4000；files 每项默认 max_lines=120 或 ranges（1–4 段、总计最多 2000 行）；零值统计字段省略。
- exec / job_query tail：自动折叠 `\r` 进度条覆盖刷屏（保留 `\r\n` 换行与原始字节游标）。
- job_query list / download_query list / upload_query list：limit=5；verbose=false，显式 true 增加详情。
- resource_query conda：details=false，只列已有环境；details=true 全量走单进程轻量 metadata 探测，显式指定 name 时才完整 import torch 探测 CUDA。
- shell_query read / shell_control open, write：max_chars=4000（256–20000）、tail=false（与 cursor 互斥）、raw=false、idle_ms=250（0–5000）、cols=160（20–500）、rows=48（5–200）；wait_ms 默认 read=0 / open=1500 / write=2000（0–30000）；expect 长度 1–256（无 NUL）。
- get_guide：start_line=1、max_lines=80（最大 200），正文按 JSON 转义后 6000 字符预算分页，响应另留有界元数据空间。workspace 默认摘要，verbose=true 增加名录和来源路径；environment 默认当前服务器操作摘要，不加载单机说明正文，仅 verbose=true 才读取并展开所选说明及来源详情，按 next_line 续读时保持该参数。

read 的 ranges、project 的 files、分页/日志游标及更大显式预算均保留。next_line/next_offset/pending/more/incomplete 不能被忽略；局部任务只需覆盖相关依赖，不强制全项目通读。

## 工具与完整参数矩阵

仅注册：get_guide、connection_query、resource_query、exec、job_query、job_control、file_query、workspace_write、download_query、download_control、upload_query、upload_control、shell_query、shell_control。

旧公开名 connect/status/diagnose/run_background/jobs/tail_log/stop_job/gpus/conda_envs/list_files/read_file/search_text/read_project/edit_file/init_project/download_file/download_status/list_downloads 均不注册、不分发、不作为隐藏别名；内部兼容函数不是 MCP 工具。登录由目标工具按需触发，手动登录使用本地连接脚本。下文 list/read/search/project/outline/status 等均为相应工具的 action 分支，不是独立公开工具。

选择器 action/resource 显式必填，不推断；未知值/参数、缺必需字段或跨分支参数（含 false/null）执行前拒绝。扁平 schema 保留 type/enum/required、嵌套结构与 additionalProperties=false；不使用 oneOf，不重复默认值/范围，但运行时仍检查类型和范围。

以下各行省略选择器本身；可选 server 沿用所选服务器，除明确列出外不接受其他参数：

- get_guide：topic/start_line/max_lines/server/verbose；server/verbose 仅 workspace/environment。
- exec：command 必填；server/cwd/conda_env/gpus/timeout_sec/max_output_chars/confirmed。
- connection_query status：server/all/verbose；diagnose：server/timeout_sec。
- resource_query gpus：server；conda：server/name/details。
- job_query list：server/project/limit/verbose；tail：job 必填，server/project/lines/cursor/max_chars/query/errors/context_lines。
- job_control start：command/name 必填，server/project/cwd/conda_env/gpus/confirmed；stop：job 必填，server/project/force。
- file_query list：path 必填，server/limit/offset/compact；read：path 必填，server/start_line/max_lines/ranges/max_chars/compact；outline：path 必填，server/max_chars/include_sha256。
- file_query search：path 必填且 query/queries 互斥必填其一，server/file_glob/case_sensitive/context_lines/limit/include_sha256/files_only/max_chars；project：path 必填，server/files/depth/offset/limit/max_chars。
- workspace_write edit：path/expected_sha256/edits 必填，server/include_diff/max_chars；create：path/content 必填，server/create_parents/executable；init：project 必填，server。
- download_query list：state/offset/limit/verbose；status：task_id 必填，wait_sec/verbose/verify_local；两分支不接受 server。
- download_control start：remote_path 必填，server/local_path；cancel/resume：仅 task_id 必填，沿用保存的服务器/路径。
- upload_query list：state/offset/limit/verbose；status：task_id 必填，wait_sec/verbose；两分支不接受 server。
- upload_control start：local_path/remote_path 必填，server/create_parents/executable；cancel/resume：仅 task_id 必填，沿用保存的服务器/路径/roots 快照。
- shell_query list：server；read：session_id 必填，cursor/max_chars/tail/raw/wait_ms/idle_ms/expect。
- shell_control open：server/command/cwd/conda_env/gpus/cols/rows/wait_ms/idle_ms/expect/max_chars/confirmed；write：session_id 必填且 text/keys 至少其一，raw/wait_ms/idle_ms/expect/max_chars/confirmed；resize：session_id/cols/rows 必填；close：session_id 必填。

嵌套项：ranges 仅 start_line/max_lines 且均必填；files 每项 path 必填，可选 start_line/max_lines 或 ranges（1–4 段、总计最多 2000 行，不与项内 start_line/max_lines 混用）；edits 每项 old_text/new_text 均必填。read 的 ranges 不与外层 start_line/max_lines/compact=false 混用；project 的 files 不与 depth/offset/limit 混用；search 的 query 与 queries 互斥。exec/start 的 confirmed 不是授权，越界仍先获明确同意，不能自动确认。

## 配置、目录与接入

默认外部目录：配置 ~/.config/remote-ws；状态 ~/.local/state/remote-ws；下载根 ~/.local/share/remote-ws/downloads。默认不设置 REMOTE_WS_TASK，所有项目共享 <下载根>/default 的记录和目录；显式 TASK 仅用于特殊隔离，使用 <下载根>/<REMOTE_WS_TASK>。下载锁按 UUID 而不是 TASK，同池允许并行。REMOTE_WS_CONFIG_DIR/REMOTE_WS_STATE_DIR/REMOTE_WS_DOWNLOAD_ROOT 分别覆盖；未设时遵循 XDG_CONFIG_HOME/XDG_STATE_HOME/XDG_DATA_HOME，再回退上述位置。覆盖值须规范绝对路径、不能为 /。

配置文件职责：
- remote-ws.conf：当前格式 FORMAT_VERSION=3，仅版本和可选 DEFAULT_SERVER，不接受共享 roots/Conda。
- ssh_config：名录/SSH 端点，明确 Host srv-<名称> 才注册；servers.d 本身不注册。单机 User/Port 在通配默认块之前（SSH 首个匹配值生效）。不改全局 ~/.ssh/config。
- known_hosts：主机记录，无密码；密钥变化先核实，不删记录绕过。
- servers.d/<名称>.conf：v3 每台独立执行配置，只按需读所选服务器，名称精确且区分大小写；缺失不继承。
- server-guides/<名称>.md：可选本地说明，不是执行配置/实时诊断，不执行其中命令，不存密码或私钥。

配置目录属当前用户且无组/他人权限（通常 0700）；文件为当前用户的普通 UTF-8 文件，最多 64 KiB，禁止路径符号链接、组/他人写入。servers.d 属当前用户且不可被组/他人写。拒绝重复/未知键，v2/v3 拒绝无 = 的非注释行。值按字面，不执行 Shell、不展开环境变量或 ~，可成对引号；# 注释独占一行。

v3 单机文件完整提供 CODE_ROOT/DATA_ROOT/CONDA_ROOT/CONDA_INIT，无初始化脚本也显式 CONDA_INIT=。ROOT 非空、规范绝对路径且不能 /，非空 CONDA_INIT 同样检查。不从全局、内置 roots 或别的服务器继承；缺文件/必需键为未配置，格式/路径/权限不安全仍报错。未选服务器损坏不阻塞当前操作。

选择顺序：server 参数 > REMOTE_WS_SERVER > DEFAULT_SERVER，无效报错、不回退；project 参数 > REMOTE_WS_PROJECT。项目 env 不扩大 roots，Conda 路径不是写入授权。只读 workspace 展示当前上下文，verbose=true 查名录和 tool/config/state/download_root/project_config/config_source 等来源详情，不读其他单机配置。workspace/environment 可查看未配置名录并返回 configured=false，roots/Conda 不补默认值；workspace 不返回 directories。名录和说明不是执行授权。

每个本地用户只需在用户级 MCP 或 Antigravity 插件注册一次，以 `${PLUGIN_ROOT}` 或绝对路径引用 mcp/remote_ws_mcp.py，Python args 含 -B/-u；业务项目不要求单独配置 MCP。用户级注册对所有项目全局可见，客户端可按工具粒度配置 eager/lazy（如默认 `slim-eager`：3 高频工具 eager + 11 低频工具 lazy）。7 个纯只读幂等查询工具标注 `readOnlyHint=true, idempotentHint=true`，`shell_query` 标注 `readOnlyHint=true, idempotentHint=false`（省略游标推进读取指针），6 个写/控工具标注 `readOnlyHint=false`。默认不设置 REMOTE_WS_TASK/REMOTE_WS_PROJECT/REMOTE_WS_SERVER，使用 default 下载池和 DEFAULT_SERVER，业务操作按需显式传 server/project；只有特殊隔离需要才显式设置稳定的 REMOTE_WS_TASK。用户级 env 是所有项目共享的固定值，不能当作随业务 cwd 自动切换的项目上下文。预计超过 30–60 秒的命令应使用 `job_control(action='start')` 而非依赖同步超时。移动安装目录须更新接入路径并重载客户端；不改 ~/.ssh/config，不覆盖已有配置。可通过 `scripts/init-config.sh` 在本地初始化/体检 `~/.config/remote-ws`，通过 `scripts/export-plugin.py` 导出纯净的 Antigravity 插件包。

以下为用户级 MCP 注册片段（不是业务项目必需配置）：

```json
{"mcpServers":{"remote-ws":{"command":"python3","args":["-B","-u","/absolute/path/to/ssh-tool/mcp/remote_ws_mcp.py"],"cwd":"/absolute/path/to/ssh-tool","enabledTools":["get_guide","connection_query","resource_query","file_query","job_query","download_query"]}}}
```

enabledTools 只按注册名筛选，不是服务器权限或 action 隔离；上例不启用写/执行工具。增加工具仍须授权且不扩大 roots。config/examples 只有占位模板，运行时不读，用户显式安装并替换占位值；不要覆盖真实配置、复制旧 MCP 配置或写入秘密，不创建或保留优化备份。示例仅为 4090a 提供完整独立配置，a100 仅为 SSH 名录占位；不据此判断任何真实服务器是否已配置。

## 旧配置兼容边界（非当前配置建议）

当前约定是 v3 独立配置；实际 configured 状态以只读 workspace 查询为准，不从安装历史推断，不为核对文档读取真实配置。

v1/v2 仅为旧配置兼容，不是推荐模板，也不自动迁移。未声明版本或 =1：共享 roots，旧 CONDA_INIT_<服务器名大写>，不读 servers.d，空 ROOT 沿用旧内置默认值，无 = 的旧行忽略。v2：内置默认值 < 全局共享值 < 所选单机覆盖，缺文件/键继承，单机空 CONDA_INIT 清除全局值。上述继承规则不适用于 v3；未知版本报错，不降级。

仅在用户明确授权迁移时，完整准备单机有效值，移除全局 roots/Conda/旧初始化键并设版本 3；核对属主/权限/无符号链接后原子应用，不创建或保留优化备份。切换期间暂停配置读取避免混合版本，先在隔离配置离线核对，通过后再恢复读取；不从旧备份恢复或重新启用共享继承。

## 指南、连接与保活内部约定

get_guide index 只返回目录，不解析配置；通用主题只读 docs/topics/<主题>.md，不再解析 mcp/guide.md。environment 默认仅通用摘要与所选服务器元数据/说明可用状态，通过元数据检查说明，不读正文；仅 verbose=true 读取并拼接所选服务器长本地说明及说明路径，续读仍须传 verbose=true。说明缺失为 server_notes_available=false，不创建模板。外部说明目录/文件属当前用户且不可被组/他人写，普通文件、无符号链接/多硬链接、最多 128 KiB；展开时再校验 UTF-8、无二进制。所有指南只读无网络、不登录、不运行说明命令；主题白名单与分页/字符上限由代码检查，不支持任意路径。

socket/登录锁默认按工具真实路径+UID 隔离在 /tmp/remote-ws-<uid>-<路径hash>（权限 0700，同工具各项目共享，不同副本独立）；若显式设 `REMOTE_WS_SOCKET_SCOPE=config`，则改按配置目录哈希共享，便于开发副本与插件目录复用同一条 SSH 连接。登录窗口短标记 15 秒防重复，之后以实际登录锁判定。连接脚本先查 socket 再验证真实链路，失效清旧 master 后登录；不捕获窗口输出。

ControlPath/UserKnownHostsFile 由工具指定，ControlMaster/ControlPersist/ServerAliveInterval/ServerAliveCountMax 等复用和心跳策略以用户授权的外部 ssh_config 为准，config/examples 不预设这些策略。ControlPersist 是无会话空闲上限，不是会话总时长；不能仅凭连接脚本提示判断实际超时。Connect.cmd 为 Windows 双击入口，scripts/connect.ps1 管窗口，connect.sh 管 WSL；不部署远端组件。

MCP 进程另提供可选内置多机保活守护线程（设环境变量 `REMOTE_WS_KEEPALIVE_SEC=30..3600` 启用，默认关闭零副作用）：按间隔仅遍历已建立本地 ControlMaster 的服务器，跳过登录中主机，以 `BatchMode=yes` 静默刷新 `ControlPersist` 计时，若确认链路已死（超时或 SSH 255 传输失败）则自动执行 `ssh -O exit` 清理僵尸 socket，不碰未登录机器、不弹窗、随 MCP 退出自动结束。keepalive.sh 仍保留供需要离线桌面通知的用户另行授权 cron/systemd 调用；文档不证明其已安装，也不自动注册。BatchMode 检查默认服务器，不弹密码；无项目 env 时使用 DEFAULT_SERVER，解析失败记录外部状态日志、不猜服务器。日志/状态/通知/锁在状态目录，锁防并发；quiet 正常无日志通知，配置错误仍记。--notify-test 测通知，-h/--help 看帮助；取消定时任务/关闭共享连接只由用户明确决定，不由业务任务擅改。

## 内部职责与不可变兼容边界

固定入口（保持路径、参数、退出码、业务 cwd 和协议）：mcp/remote_ws_mcp.py 为 stdio JSON-RPC，只往 stdout 写协议（纯本地 `initialize`/`ping`/`tools/list`/`get_guide` 主线程内联，其余阻塞/远端 `tools/call` 由懒初始化线程池并发派发，`send()` 加锁防交错，EOF 等待在途任务完成后再按需关闭已加载的 `remote_ws.worker_pool` 与 `remote_ws.shell_sessions`）；mcp/local_connection.py 为连接 CLI（`is_connected()` 提供仅正结果短 TTL 缓存，由 `REMOTE_WS_CONN_CACHE_SEC` 控制，默认 3 秒、0 禁用，不缓存负结果，在 `close_master`/诊断/SSH 255/保活超时时立即失效并驱逐该机空闲 worker 与交互会话）；mcp/download_worker.py <task_id> <lock_fd> 与 mcp/upload_worker.py <task_id> <lock_fd> 为独立本地 worker。内部模块不是新入口。所有本地 Python 调用用 -B；Shell/PowerShell 调连接 CLI 必须显式 python3 -B，不能依赖调用者环境变量。安装目录无运行时缓存；.gitattributes 维持 WSL LF、Windows CRLF。

模块边界：
- remote_ws/config.py：v3 解析、v1/v2 兼容、所选服务器执行上下文；validation.py：共享异常身份；paths.py：可信远端 roots/请求路径；write_guard.py：越界写启发式（不是完整 Shell 沙箱）。
- commands.py：exec/resource_query 参数、cwd/环境/GPU 编排与结果投影；transport.py：SSH 复用、Shell/远程 Python（单次调用使用 `python3 -S -B -c` 跳过 `site` 与字节码）、stdin JSON 请求（经 `worker_pool` 复用或 `REMOTE_WS_WORKER_IDLE_SEC=0` 回退单次）、有限 stdout/stderr、超时/错误边界，不混业务定位或下载字节流。
- worker_pool.py：按服务器维护有界内存持久远端 Python NDJSON 工作进程池（每机上限 3 个、LIFO 复用、无远端落盘或常驻守护，经现有 SSH ControlMaster 运行 `python3 -S -B -u -c`，按源码 SHA-256 前缀缓存编译字节码，每次请求使用全新 globals 字典隔离，空闲 `REMOTE_WS_WORKER_IDLE_SEC` 秒（默认 120、上限 3600、0 禁用池）或 stdin EOF 自动退出）；仅 `remote_json` 使用（`exec`/`download_stream` 不走池），写/停等变更操作绝不自动重试，仅只读操作在陈旧缓存 worker 执行前断连时最多重建一次。
- shell_sessions.py / shell_tools.py：本地 PTY 交互式会话引擎与 MCP 适配（复用现有 `ssh -tt` ControlMaster，零远端部署，纯标准库，1 MiB 滚动缓冲、流式 ANSI 清理与 `alt_screen` 标记、单次 `wait_ms`/`idle_ms`/`expect` 等待、命名 `keys`、`TIOCSWINSZ`/`SIGWINCH` `resize`、密码提示检测与不回显、v3 `resolve_context` 与启发式 `write_guard`）；配额由 `REMOTE_WS_SHELL_MAX_SESSIONS`（默认 8，每机 4）和 `REMOTE_WS_SHELL_IDLE_SEC`（默认 600，限 60–3600）控制，首次 `open` 前零后台线程。
- download_state.py：任务命名空间、本地安全路径、记录/投影、参数、本地核验、进程身份/锁；downloads.py：请求/目的地/启动取消续传及交接；download_stream.py：前缀校验、传输、checkpoint、最终发布。
- upload_state.py：上传池目录（`<STATE_DIR>/uploads/<pool>/.jobs/`）、UUID 锁、原子记录/投影、`safe_local_source`（含 `~/.ssh`/`CONFIG_DIR`/伪 FS 拒绝清单）；uploads.py：上传参数校验、启动、pidfd 取消、手动续传及交接；upload_stream.py：双向 JSON+原始字节流、`verifying_local` 前缀核验、传输 checkpoint 与最终发布；独立入口 `mcp/upload_worker.py`。
- sources/：显式组合的内存远程源码，不是部署目录（含 `sources/files.py`、`sources/jobs.py`、`sources/outline.py` 代码骨架提取、`sources/upload.py` 上传接收与原子发布）；remote_common.py 提供安全源码基础并对 `hashlib`/`codecs`/`difflib` 做懒加载代理以减少远端启动开销。
- job_tools.py：项目范围任务编排/日志/安全停止，sources/jobs.py 组合内嵌实现；project_tools.py：init 和 project；file_tools.py：文件/下载适配；text_tools.py：搜索；guide_tools.py：按需指南。入口不复制配置、状态或 SOURCE。

保留既有模块兼容导出、异常类身份和 HEADER_SOURCE/CURSOR_HELPERS/REMOTE_SOURCE 等 SOURCE 组合接口；不增加远程执行次数，不重新解释既有任务记录/游标，不自动重试不确定启动/停止。命令用户值经 stdin JSON，不拼入 Shell 源码。

下载不迁移记录：<下载根>/<池名>/.jobs/<task_id>.json、<task_id>.part 保持原位置，池名默认 default，显式 TASK 才隔离。每个下载完整 UUID 使用 <task_id>.lock，不再以 active.lock 串行锁住整个池；同 TASK 可并行，不自动清理旧锁文件或既有记录。记录状态/阶段/偏移/摘要/源身份/实际服务器与 roots 快照/进程/交接字段仍可读取，内部令牌等不公开。保持原子写/fsync、每个 UUID 的非阻塞排他锁、同锁 fd 跨进程交接、启动窗口、PID 启动身份核验；取消用 pidfd，仅停核验 worker，保留部分文件，不关共享 master。新下载固定来源，续传沿用保存的服务器/路径/roots 快照，已有下载仍可查询/取消/手动续传；cancel/resume 只接受完整下载 ID，不接受前缀，默认查询不读成品，显式 verify_local 不回写。

下载流 protocol=1 不变：stdin JSON 请求 operation/path/roots/offset/identity/prefix_sha256；stdout 一行 JSON 头（ok/protocol/path/identity/offset/length）＋精确 length 原始字节＋一行 JSON 尾（ok/sha256/stable）。不插日志、不解码字节或改普通 JSON 应答。整文件摘要、源稳定性和 SSH 成功退出后才无覆盖发布；失败不自动重连。仅在 worker 验证保存前缀后截未持久化尾部。

上传记录位于 `<STATE_DIR>/uploads/<pool>/.jobs/`（与下载池分离，共用 `REMOTE_WS_TASK` 池名、默认 `default`），按完整 UUID 加锁 `<task_id>.lock`、原子写/fsync、pidfd 取消并保留远端同目录 `.remote-ws-upload-<task_id>.part`；上传不走持久 `worker_pool`。`upload_protocol=1` 为双向单 SSH 流：stdin 一行 JSON 头（operation/protocol/path/roots/create_parents/executable/part_name/total_size/resume）＋精确 `remaining` 原始字节＋一行 JSON 尾（sha256/stable 或 abort）；stdout 一行 Ready JSON（ok/protocol/ready/path/offset/prefix_sha256/remaining）＋一行 Final JSON（ok/protocol/published/path/size/sha256）。远端校验目标不存在、磁盘空间、`part_name` 属主/硬链接；本地核验 `prefix_sha256` 一致后才续传，最终 `fchmod`（`0755`/`0644`）＋`fsync`＋`os.link` 无覆盖发布并清理 `.part`。

任务保留 job-v2 头、旧日志只读识别、任务 ID 退出标记、PID/属主/启动时钟/服务器启动标识/进程组/会话核验和 pidfd 安全停止；无安全支持时报限制，不退回猜 PID。tail 仍用现有紧凑游标编码、服务器/路径/文件身份/偏移/过滤绑定及续读边界，不重新解释旧游标。下载和任务的底层安全/协议不因默认摘要缩小而变化。

## 验证与发布

标准库回归默认离线、使用隔离配置，不读改真实配置：

```bash
python3 -B -m unittest discover -s tests -v
PYTHONPATH=tests python3 -B -m unittest test_guide_server test_on_demand_contract test_entry_contracts test_config_transport test_context_consumers test_remote_ws -v
```

修改 MCP/脚本还须编译改动 Python；无缓存语法检查可用 `python3 -B -c 'import pathlib, sys; [compile(pathlib.Path(p).read_text(encoding="utf-8"), p, "exec") for p in sys.argv[1:]]' <文件>`。通过真实 stdin JSON-RPC initialize/tools/list/tools/call 验证成功/失败边界；改 .sh 至少 bash -n。不用会显式写缓存的 py_compile 作为无缓存检查。test_no_bytecode 覆盖所有本地入口及脚本显式 -B；不能只验 MCP/worker，不能用环境变量掩盖遗漏。覆盖下载/任务协议的离线测试不等于联网实传。

文档/示例用隔离配置验收，可单独运行 `PYTHONPATH=tests python3 -B -m unittest test_config_examples test_independent_config test_guide_server test_on_demand_contract test_output_contract test_release_contract -v`。运行前后比较含忽略文件的目录快照，不依赖 Git 状态，不遗留日志/报告/缓存或备份。真实服务器验收只用 remote-ws MCP，经授权使用本人随机隔离文件/进程并清理；不读写其他用户目录、不抓登录输出。超时/断线先查状态，不重复执行。

改约定同步 AGENTS、对应指南和工具描述，导航变化同步 mcp/guide.md；服务器长说明只放外部说明，避免重复清单。响应字节比例不直接代表账单 token 比例。

发布仅用户明确要求才执行；本轮不做 Git 操作。私钥仅留 ~/.ssh，绝不读取/复制/提交；示例不含真实主机/账号/内网地址/本机路径。发布排除 .git、缓存、旧 mcp/known_hosts*、downloads、logs 和优化备份，检查秘密、真实配置与数据；用户按 config/examples 建外部配置并以绝对路径在用户级注册一次，默认不设置 TASK、所有项目共享 default 下载池，显式 TASK 仅作特殊隔离，远端不部署组件。
