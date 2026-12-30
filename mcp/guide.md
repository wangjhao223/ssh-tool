# remote-ws 操作导航

0.22.0，14 个公开工具：get_guide、connection_query、resource_query、exec、job_query、job_control、file_query、workspace_write、download_query、download_control、upload_query、upload_control、shell_query、shell_control（带标准只读/写 annotations 与并发派发）；旧公开名不是隐藏别名。直接调用目标工具，自动按需登录，不先查连接。v3 按所选服务器读取完整独立配置，不继承共享 roots/Conda。核心安全底线见根目录 `AGENTS.md`。

用户级 MCP / 插件一次注册后对所有项目全局可见，业务项目不要求单独配置 MCP；支持客户端按工具粒度配置 eager/lazy。默认不设置 REMOTE_WS_TASK，所有项目共享 default 下载记录和目录，同 TASK 可并行，每个下载 UUID 独立锁；显式 TASK 仅用于特殊隔离。取消/续传仍须完整下载 ID，不覆盖目标、保留部分文件、SHA-256/pidfd/手动续传与服务器 roots 快照安全约定不变。

按任务选择 `get_guide(topic='<主题>')`：

- `workspace`：当前服务器/项目/task、配置状态与实际路径；完整名录和维护路径用 `verbose=true`。
- `connection`：本地连接状态、网络诊断、用户登录。
- `files`：定位相关文件/依赖、分段读取、校验编辑、初始化项目。
- `jobs`：GPU、短命令、长任务、项目日志与安全停止。
- `shell`：交互式 PTY 会话、单次等待结算、命名按键、尺寸调整与安全边界。
- `downloads`：启动、查进度、取消、手动续传。
- `uploads`：大文件/二进制后台上传、远端权威前缀 SHA-256 续传、取消与安全边界。
- `environment`：通用环境操作摘要及所选服务器元数据/说明可用状态；`verbose=true` 才读取并展开所选服务器长说明。
- `troubleshooting`：按错误选择下一步。
- `maintenance`：完整参数矩阵、配置/历史、内部职责、兼容协议、测试与发布。

默认使用紧凑摘要和有界输出；需要更多时显式传 `verbose`、行数/字符预算或续读位置，不把局部任务扩大成全项目阅读。`action`/`resource` 必须显式给出，未知/跨分支参数（含 false/null）拒绝；参数错误先修正。

`get_guide()` 只返回目录、不解析配置。正文来自 `docs/topics/<主题>.md`，按 `start_line`/`max_lines` 和返回的 `next_line` 续读。`server`/`verbose` 仅适用于 workspace/environment。指南只读、无网络、不创建目录；服务器说明只读所选服务器的本地记录，不执行其中命令、不代替实时诊断。未配置返回明确状态，不伪造 roots。
