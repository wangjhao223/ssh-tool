# 后台上传与续传

`upload_control` 与 `upload_query` 在本地 WSL 后台通过独立 SSH 连接向远端流式上传任意二进制/大文件，不部署远端辅助组件、不走持久 `worker_pool`。小文本文件（UTF-8、4 MiB 以内）仍可用 `workspace_write(action='create')` 直接新建；大文件或二进制文件一律使用 `upload_control`。

## 操作

```text
upload_control {"action":"start","local_path":"<本地文件>","remote_path":"<远端目标>"}
upload_control {"action":"start","local_path":"<本地文件>","remote_path":"<远端目标>","create_parents":true,"executable":true}
upload_query   {"action":"list"}
upload_query   {"action":"status","task_id":"<上传ID>"}
upload_control {"action":"cancel","task_id":"<上传ID>"}
upload_control {"action":"resume","task_id":"<中断上传ID>"}
```

- `start` 必填 `local_path` 和 `remote_path`，可选 `server`、`create_parents`、`executable`（默认 `0644`，`true` 设为 `0755`）。`local_path` 支持 WSL 路径及 Windows `C:\...` 路径（经 `wslpath -u` 转换）；`remote_path` 须位于所选服务器授权 `CODE_ROOT`/`DATA_ROOT`/临时目录内，不能是根目录本身。
- `list` 只读当前池本地记录，无网络，不接受 `server`；默认 5 项摘要，支持 `state`/`offset`/`limit`/`verbose`。`status` 查指定 `task_id` 进度，支持 `wait_sec`/`verbose`，不接受 `server`。
- `cancel`/`resume` 仅接受完整 32 位十六进制 `task_id`，不支持前缀或覆盖 `server`/`local_path`/`remote_path`。

## 池隔离与记录

默认不设置 `REMOTE_WS_TASK`，所有项目共享 `default` 上传池（与下载池分开存放）：`<STATE_DIR>/uploads/<pool>/.jobs/`（默认 `~/.local/state/remote-ws/uploads/default/.jobs/`）。显式设置稳定的 `REMOTE_WS_TASK` 才做池隔离，禁止跨池查询或控制；每个上传 UUID 使用独立锁 `<task_id>.lock`，同池可并行多个上传。

## 判断完成、取消与续传

状态与阶段：`starting → verifying_remote / verifying_local → transferring → verifying_final → completed`。只有完整传输、远端校验整文件 SHA-256 与源稳定性并完成无覆盖发布后才进入 `completed`；字节到 100% 不代表完成。

- **原子无覆盖发布**：先写入同目录隐藏部分文件 `.remote-ws-upload-<task_id>.part`（权限 `0600`），校验完成后 `os.fchmod`（`0755`/`0644`）并 `fsync`，再以 `os.link` 原子发布到最终路径（已存在则失败，不覆盖），最后清理 `.part`。
- **安全取消**：`cancel` 核对本地进程启动身份后用 `pidfd` 停止本地上传 worker，保留远端 `.part` 供手动续传；绝不关闭共享 SSH ControlMaster，也不退回猜 PID。
- **远端权威前缀 SHA-256 续传**：`resume` 仅手动触发，沿用记录保存的 `server`/`remote_path`/`roots`/`create_parents`/`executable`/`part_name` 快照，按需登录后先由远端回报 `.part` 长度与前缀 `prefix_sha256`；本地校验源身份及相同前缀 SHA-256 通过后才续传剩余字节。源文件变化或远端 `.part` 损坏时立即拒绝，不清空、不覆盖。

## 本地与远端安全边界

- **本地读取拒绝清单**：仅允许无符号链接解析后的普通文件（`S_ISREG`）；严禁读取 `~/.ssh`、`CONFIG_DIR`（含配置与私钥/说明）、`/proc`、`/sys`、`/dev` 以及 `/etc/shadow`、`/etc/gshadow`。
- **远端写入边界**：受所选服务器授权 roots 与符号链接检查约束；上传前检查远端剩余空间（剩余字节 + 1 MiB）。
- 所有分支选择器 `action` 显式必填，未知或跨分支参数（含 `false`/`null`）在登录和启动前拒绝。状态不明先用 `upload_query` 查记录，勿重复 `start` 或 `cancel`。协议与模块边界见 `maintenance`。
