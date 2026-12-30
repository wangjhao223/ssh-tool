# 下载、进度与续传

## 操作

```text
download_control {"action":"start","remote_path":"<远端文件>"}
download_query {"action":"list"}
download_query {"action":"status","task_id":"<下载ID>"}
download_control {"action":"cancel","task_id":"<下载ID>"}
download_control {"action":"resume","task_id":"<中断下载ID>"}
```

默认不设置 REMOTE_WS_TASK，所有项目共享 default 下载池的记录和目录，目录为 ~/.local/share/remote-ws/downloads/default；可在 workspace 查看当前池。仅在特殊隔离需要时显式设置稳定的 REMOTE_WS_TASK（字母数字_.-，最多 64 字符），使用 <下载根>/<REMOTE_WS_TASK>；根目录覆盖及维护路径见 maintenance。

start 返回完整下载 UUID（task_id），在本地 WSL 后台下载。默认目标为 <池目录>/<服务器>/<远端绝对路径去掉开头斜杠>；local_path 可自定义，但相对路径及 WSL/Windows 绝对路径都须在当前池目录内。不覆盖目标、不绕过符号链接、不使用内部 .jobs；同池并行下载同一来源时须指定不同目标，不能覆盖或争用已有成品。

每个下载 UUID 使用独立锁，同 TASK/同 default 池可并行多个下载；同一 UUID 的启动交接、取消和续传仍互斥，busy 仅表示该下载被占用，不是整个池繁忙。显式 TASK 只隔离记录/目录，不是启用并行的前提；禁止跨池查询/控制。cancel/resume 仍只接受完整 task_id，不支持前缀，沿用记录的服务器/路径，不接受 server/remote_path/local_path。

list 只读当前池本地记录，无网络；默认 5 项摘要，`limit`/`offset`/`state` 调整范围，损坏记录列 unreadable_task_ids。默认池中新对话/其他项目可找回同一批 ID；显式隔离时须使用相同 REMOTE_WS_TASK。默认摘要，`verbose=true` 查时间等详情。共享记录可见不代表可以取消其他项目的下载，操作前先核对完整 ID、路径与归属。

status 查状态/阶段、字节、进度及路径；传输中有速度/ETA，仅作参考。`verbose=true` 查部分文件/摘要/进程信息，内部令牌、roots、交接字段不对外暴露。默认查询不读成品；`verify_local=true` 仅对 completed 记录核验当前本地文件大小和 SHA-256，报告缺失/不符/变化等结果，不改记录、不修复、不重下。两种查询都不接受 server。

## 判断完成与恢复

starting → verifying_local → verifying_remote → transferring → verifying_final → completed。running 包括校验，100% 字节不是完成；只有完整接收、SHA-256 一致、源稳定且传输成功，才无覆盖发布，成功含 windows_path 和整文件 sha256。接收前检查磁盘空间。

cancel 核对本地进程身份，以 pidfd 停 worker，保留部分文件，不关闭共享 SSH。resume 手动触发，必要时按需登录，交接后台后校验双方前缀，不占住 MCP；源身份/大小/修改时间或前缀不符会 interrupted，不自动重连、清空或覆盖。

记录/部分文件留在当前池目录 .jobs，固定最初服务器及 roots 快照，改默认服务器或当前配置不改变来源；重启 MCP/新对话可继续查询。硬中断后只信最后持久化且校验通过的前缀，worker 验证后才丢弃未保存尾部；MCP 退出通常继续，WSL 退出会中断。状态不明先查，不重复启动或取消。

action 显式必填；download_control 的 start 需 remote_path，cancel/resume 需 task_id；download_query 的 status 需 task_id。上述均是对应工具的 action 分支，不是独立公开工具。未知/跨分支参数拒绝。大文件/二进制上传见 `uploads` 主题（`upload_control`）；无整目录下载/删除工具，不部署服务器辅助文件。记录/锁/fd/PID 核验与 protocol=1 字节流保持兼容，细节和完整参数见 maintenance。
