# 交互式 Shell / PTY 会话

`shell_control` 与 `shell_query` 复用现有 SSH ControlMaster（`ssh -tt`、`BatchMode=yes`）在本地 PTY 中维持有状态远端会话，不部署远端辅助组件、不依赖 `tmux`。`shell_query` 仅读远端会话状态与输出（省略 `cursor` 会推进游标，标注 `readOnlyHint=true, idempotentHint=false`）；`shell_control` 归为写/控工具。

## 选择执行方式

- 无状态短命令：`exec`（默认首选，退出码清晰、输出有界）。
- 预计超过 30–60 秒或需脱离连接运行的任务：`job_control(action='start')`（日志落盘、可安全停止）。
- 需要跨调用保留 Shell 状态（`cd`/环境变量）、交互式 REPL（`python`/`gdb`）或按提示响应/发送按键的命令：`shell_control` + `shell_query`。

## 常用操作与单次等待

```text
shell_control {"action":"open","cwd":"demo","conda_env":"<已有环境>"}
shell_control {"action":"write","session_id":"sh_0123abcd","text":"python3 -i"}
shell_control {"action":"write","session_id":"sh_0123abcd","keys":["ctrl-c"]}
shell_control {"action":"resize","session_id":"sh_0123abcd","cols":160,"rows":48}
shell_query   {"action":"read","session_id":"sh_0123abcd"}
shell_query   {"action":"list"}
shell_control {"action":"close","session_id":"sh_0123abcd"}
```

- 默认启动：未传 `command` 时启动交互式 `${SHELL:-/bin/bash} --norc -i`，避免 `.bashrc` 覆盖 `conda_env`/`CUDA_VISIBLE_DEVICES`/`PATH` 并减少提示符 ANSI 噪声；需要登录环境时显式传 `command="bash -l"`。默认终端尺寸 `160×48`（`cols` 20–500、`rows` 5–200），`resize` 通过 `TIOCSWINSZ` + `SIGWINCH` 通知远端。
- 单次等待结算：`open`（默认 `wait_ms=1500`）、`write`（默认 `wait_ms=2000`）与 `read`（默认 `wait_ms=0`，上限 `30000`）均支持 `wait_ms`、`idle_ms`（默认 `250`，0–5000）和 `expect`（长度 1–256、无 NUL 的正则，匹配去 ANSI 后的增量输出，拒绝明显嵌套量词 ReDoS）。`idle_ms > 0` 时至少收到 1 字节输出后在静默期满即提前返回，快命令单次调用即可拿到结果；慢命令返回 `session_id` 后用 `shell_query(action='read')` 续读。
- `write` 默认 `raw=false`，仅在提供 `text` 时自动补 `\r` 回车提交；传 `raw=true` 时原样写入且不补 `\r`。`keys` 数组支持大小写不敏感命名按键：`ctrl-a`..`ctrl-z`（或 `C-a`..`C-z`）、`enter`/`cr`、`space`、`tab`、`esc`、`backspace`/`bs`、`delete`/`del`、`up`/`down`/`left`/`right`、`home`/`end`、`pgup`/`pgdn`、`f1`–`f12`；未知键名在写入前拒绝。

## 输出缓冲、游标与全屏标识

- 会话输出由后台线程持续排空并保存在约 1 MiB 的单调游标滚动缓冲中；超出淘汰旧块，响应返回 `cursor`、`next_cursor`、`has_more`、`buffer_start_cursor`、`dropped_chars`、`state`、`exit_code`。`read` 省略 `cursor` 时从上次投递位置续读，`tail=true` 读取尾部窗口（与 `cursor` 互斥）；`max_chars` 默认 `4000`（256–20000）。
- 默认 `raw=false` 输出经过流式 ANSI 清理（去除 CSI/OSC/DCS/2 字符转义并处理 `\r` 进度条与 `\b` 退格），`raw=true` 返回原始解码文本。检测到 `\x1b[?1049h`/`l` 时设置 `alt_screen: true/false`，提示全屏 TUI 已进入/退出；v1 不提供 2D VT 帧缓冲，避免在 PTY 中盲操全屏编辑器。

## 安全边界与生命周期

- `write_guard` 仅为启发式拦截，不是沙箱：`open(command=...)` 及 `write(text=..., raw=false)` 会基于会话初始 `cwd`/`conda_env` 做越界写检查，命中须先获用户明确同意后同参传 `confirmed=true`。会话内 `cd` 或进入 Python/gdb REPL 后的真实路径变化无法静态跟踪；在 REPL 内遇到误报时可改用 `raw=true` 或经用户同意后显式 `confirmed=true`。
- 密码提示安全：在去 ANSI 输出中检测到 `password:`/`passphrase:`/`enter pin:`/`verification code:`（含 `[sudo]`）时，响应设置 `password_prompt: true` 并附警告。绝不索要、读取或向 PTY 输入密码；处于密码提示时 `write` 会拒绝非空 `text`，仅允许 `keys`（如 `keys: ["ctrl-c"]`）取消或交由用户在独立终端操作。`write` 响应绝不回显发送的 `text`。
- 配额与清理：默认最多 8 个会话（环境变量 `REMOTE_WS_SHELL_MAX_SESSIONS` 调整，每机上限 4 个），空闲 `600s` 自动回收（`REMOTE_WS_SHELL_IDLE_SEC`，限制 `60..3600`）。`close`、空闲回收、断线驱逐与 MCP 退出清理仅终止单个本地 PTY 子进程（`SIGTERM` → 等待 2s → `SIGKILL`），绝不关闭共享 SSH ControlMaster。

所有分支选择器 `action` 显式必填，未知或跨分支参数（含 `false`/`null`）执行前拒绝。完整参数矩阵与内部模块边界见 `maintenance`。
