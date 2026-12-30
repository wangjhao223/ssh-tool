# remote-ws 规则

本地为 WSL，远端服务器操作一律用 `remote-ws_ssh` MCP（首次使用或调用 lazy 工具先读 `remote-ws` Skill 速查参数），勿用本地 Bash 替代。若刚打开项目首轮未见 `remote-ws_ssh`，属工作区 MCP 冷启动竞态，提示用户重发一次即可，勿误判配置损坏。

- 直接调目标工具按需弹窗登录；绝不索要/读取/保存密码，连接失败原样转交工具返回的绝对登录命令；不关闭共享 SSH。
- 禁读写他人 `/home`、`/data`；写操作（含脚本写出）仅限所选服务器授权 `CODE_ROOT`/`DATA_ROOT`/临时目录，越界须先获同意再同参 `confirmed=true`（`workspace_write` 不绕过）；代码放 `CODE_ROOT/<项目>`，数据/日志放 `DATA_ROOT/<项目>`。
- GPU 前先查空闲卡；用 `conda_env` 选已有环境，不在远端装依赖/组件；>30–60s 任务走 `job_control(action='start')`；大文件/二进制上传用 `upload_control`（禁传 `~/.ssh`/配置）；交互式 PTY 用 `shell_control`/`shell_query`（禁向 PTY 输密码）；超时/断线/部分失败先查任务/日志/文件，禁自动重跑/重写/重复停止。
- 省上下文：独立只读查询同轮并行；先 `file_query(search, files_only=true)` 或 `outline` 定位再 `read(ranges=[...])` 定点读，编辑默认 `include_diff=false`。
