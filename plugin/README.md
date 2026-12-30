# Remote Workspace (`remote-ws`) Antigravity Plugin

将 `remote-ws`（0.22.0）封装为 Antigravity 全局插件，适用于在 WSL 环境下通过共享 SSH ControlMaster 安全操作远端 Linux/GPU 服务器。

## 包含内容

- **MCP Server (`remote-ws_ssh`)**：通过 `/usr/bin/python3 -B -u "${PLUGIN_ROOT}/mcp/remote_ws_mcp.py"` 启动，公开 14 个带标准 `annotations` 的工具，支持远端调用并发派发、低上下文 `slim-eager` 分层加载（默认 3 个最高频工具 eager + 11 个按需 lazy），以及进程内多机静默保活与僵尸 socket 自动清理（`REMOTE_WS_KEEPALIVE_SEC=300`）。
- **全局规则 (`rules/AGENTS.md`)**：高度精简的常驻安全红线（约 180 tokens），避免污染本地项目上下文。
- **按需技能 (`skills/remote-ws/SKILL.md` + `references/setup.md`)**：精简 14 工具单行参数速查卡与省 token 工作流，首次配置与心跳指南拆入子文件按需读取。

## 快速开始

1. 在 WSL 终端初始化并检查外部配置（目录权限须为 `0700`，绝不覆盖已有配置）：
   ```bash
   bash ~/.gemini/config/plugins/remote-ws/scripts/init-config.sh
   # 编辑 ~/.config/remote-ws/{remote-ws.conf,ssh_config,servers.d/*.conf}
   bash ~/.gemini/config/plugins/remote-ws/scripts/init-config.sh --check
   ```
2. 如需手动提前登录、关闭共享连接或执行保活：
   ```bash
   bash ~/.gemini/config/plugins/remote-ws/scripts/connect.sh <server>
   bash ~/.gemini/config/plugins/remote-ws/scripts/connect.sh <server> --close
   bash ~/.gemini/config/plugins/remote-ws/keepalive.sh
   ```
