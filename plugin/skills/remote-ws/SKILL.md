---
name: remote-ws
description: Remote Linux/GPU server workflows via remote-ws_ssh MCP (10-tool parameter cheatsheet, GPU/Conda jobs, file ops, downloads, and troubleshooting).
---

# remote-ws 速查手册

## 10 工具单行参数卡（`action`/`resource` 必填，未知或跨分支参数报错）

- `exec`: `command*`, `server`, `cwd`, `conda_env`, `gpus`, `timeout_sec`, `max_output_chars`, `confirmed`（>30–60s 改用 `job_control`）
- `file_query`: `path*`, `server` +
  - `action='list'`: `offset`, `limit`
  - `action='read'`: `start_line`/`max_lines`/`compact` 或 `ranges:[{start_line,max_lines}]`, `max_chars`
  - `action='search'`: `query*`, `file_glob`, `files_only`, `include_sha256`, `case_sensitive`, `context_lines`, `limit`, `max_chars`
  - `action='project'`: 索引(`depth`,`offset`,`limit`) 或批读(`files:[{path,start_line?,max_lines?}]`), `max_chars`
- `workspace_write`: `server` +
  - `action='edit'`: `path*`, `expected_sha256*`, `edits*:[{old_text,new_text}]`, `include_diff`, `max_chars`
  - `action='create'`: `path*`, `content*`, `create_parents`, `executable`（原子新建不覆盖，返回 `sha256`）
  - `action='init'`: `project*`
- `resource_query`: `server` + `resource='gpus'` | `resource='conda'`(`name`, `details`; 全量 `details=true` 走快速 metadata，指定 `name` 才测 CUDA)
- `job_query`: `server`, `project` + `action='list'`(`limit`,`verbose`) | `action='tail'`(`job*`,`lines`,`cursor`,`max_chars`,`query` 或 `errors`,`context_lines`)
- `job_control`: `server`, `project` + `action='start'`(`command*`,`name*`,`cwd`,`conda_env`,`gpus`,`confirmed`) | `action='stop'`(`job*`,`force`)
- `connection_query`: `action='status'`(`server`,`all`,`verbose`) | `action='diagnose'`(`server`,`timeout_sec`)
- `download_query`: `action='list'`(`state`,`offset`,`limit`,`verbose`) | `action='status'`(`task_id*`,`wait_sec`,`verbose`,`verify_local`)
- `download_control`: `action='start'`(`remote_path*`,`server`,`local_path`) | `action='cancel'|'resume'`(`task_id*` 完整 UUID)
- `get_guide`: `topic`(`index`|`workspace`|`connection`|`files`|`jobs`|`downloads`|`environment`|`troubleshooting`|`maintenance`), `start_line`, `max_lines`, `server`/`verbose`(仅 `workspace`/`environment`)

## 省 Token 工作流

1. **并行只读**：开局需要多项信息时，同轮并行调用 `resource_query(gpus)` + `resource_query(conda)` + `file_query(project)`，利用 MCP 并发派发减少轮次。
2. **精准读改**：先 `file_query(action='search', files_only=true, include_sha256=true)` 定位文件与行号，再 `read(ranges=[...])` 只读目标片段，随后 `workspace_write(edit)`（保持 `include_diff=false`）。
3. **长任务看日志**：启动后用 `job_query(action='tail', cursor=...)` 增量续读，排错优先加 `errors=true`；日志与 `exec` 会自动折叠 `\r` 进度条。
4. **排障**：断线/超时先 `connection_query(action='diagnose')` 区分网络与认证故障；写/停超时先查 `file_query`/`job_query`，勿盲目重跑。

首次初始化 `~/.config/remote-ws/`、密码服务器 `ssh_config` 心跳配置、手动登录及保活细节，按需读取 `references/setup.md`。
