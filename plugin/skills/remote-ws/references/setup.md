# remote-ws 外部配置、WSL 登录与保活参考

插件安装目录运行时保持只读，真实配置外置在 `~/.config/remote-ws/`（目录 `0700`、文件 `0600`、禁止符号链接，绝不存放密码或私钥）。

## 首次初始化与离线体检

```bash
bash ~/.gemini/config/plugins/remote-ws/scripts/init-config.sh
# 编辑 ~/.config/remote-ws/{remote-ws.conf,ssh_config,servers.d/<服务器名>.conf}
bash ~/.gemini/config/plugins/remote-ws/scripts/init-config.sh --check
```

- `remote-ws.conf`：`FORMAT_VERSION=3` 与可选 `DEFAULT_SERVER=<服务器名>`。
- `servers.d/<服务器名>.conf`：每台独立填写 `CODE_ROOT`、`DATA_ROOT`、`CONDA_ROOT`、`CONDA_INIT`（无初始化脚本写 `CONDA_INIT=`），v3 不继承共享配置。
- 可选 `server-guides/<服务器名>.md`：记录单机注意事项，调用 `get_guide(topic='environment', verbose=true)` 按需展开。
- `ssh_config`：每台机写 `Host srv-<服务器名>`，独立 `User`/`Port` 写在通配块之前。强制密码认证的服务器建议在末尾加原生心跳通配块：

```sshconfig
Host srv-*
    ControlMaster auto
    ControlPersist 8h
    ServerAliveInterval 15
    ServerAliveCountMax 3
    TCPKeepAlive yes
```

## WSL 登录与保活

- 插件默认开启 `REMOTE_WS_LOGIN_GUI=1`（未连接时 WSL 弹独立 Windows 窗口输密码）与 `REMOTE_WS_KEEPALIVE_SEC=300`（MCP 进程内每 5 分钟对已登录服务器静默刷新 `ControlPersist` 并自动清理休眠/断网残留的僵尸 socket，不碰未登录机器、不弹窗）。
- 手动登录 / 断开共享连接（须用插件目录内脚本，除非启用了 `REMOTE_WS_SOCKET_SCOPE=config`）：
  ```bash
  bash ~/.gemini/config/plugins/remote-ws/scripts/connect.sh <服务器名>
  bash ~/.gemini/config/plugins/remote-ws/scripts/connect.sh <服务器名> --close
  ```
