#!/usr/bin/env bash
# 初始化或离线体检 remote-ws 外部配置目录（默认 ~/.config/remote-ws）。
# 仅由用户在终端显式执行；绝不覆盖已有真实配置，所有 Python 调用显式使用 -B。
# 用法:
#   bash scripts/init-config.sh          初始化缺失的目录与模板（不覆盖已有文件）
#   bash scripts/init-config.sh --check  离线检查目录权限、格式与各服务器 v3 配置状态
#   bash scripts/init-config.sh -h|--help
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)
DIR=$(cd "$SCRIPT_DIR/.." && pwd)

usage() {
  echo "用法: bash scripts/init-config.sh [--check|-h|--help]"
  echo "  （无参数）  创建 0700 配置目录并仅复制缺失的示例模板（绝不覆盖已有配置）"
  echo "  --check     离线校验配置目录权限、格式及已注册服务器的 v3 配置状态"
}

check_config() {
  python3 -B - "$DIR/mcp" <<'PY'
import os, sys
sys.path.insert(0, sys.argv[1])
from remote_ws import config

errors = []
try:
    cfg_dir = config.check_config_dir()
    print(f"[OK] 配置目录: {cfg_dir} (0700)")
except config.LoginError as err:
    print(f"[FAIL] {err}")
    sys.exit(1)

try:
    values = config.read_config()
    version = values.get("FORMAT_VERSION", "1")
    default = values.get("DEFAULT_SERVER", "(未设置)")
    print(f"[OK] remote-ws.conf: FORMAT_VERSION={version}, DEFAULT_SERVER={default}")
except config.LoginError as err:
    print(f"[FAIL] remote-ws.conf: {err}")
    errors.append(str(err))
    values = None

try:
    servers = config.configured_servers()
    if servers:
        print(f"[OK] ssh_config 已注册服务器 ({len(servers)}): {', '.join(servers)}")
    else:
        print("[WARN] ssh_config 中尚未注册任何 Host srv-<名称> 服务器")
except config.LoginError as err:
    print(f"[FAIL] ssh_config: {err}")
    errors.append(str(err))
    servers = []

if values is not None and servers:
    for name in servers:
        try:
            ctx = config.resolve_context(name, allow_unconfigured=True)
        except config.LoginError as err:
            print(f"[FAIL] 服务器 {name}: {err}")
            errors.append(f"{name}: {err}")
            continue
        if ctx.get("CONFIGURED", True):
            print(f"[OK] 服务器 {name}: 已配置 (CODE_ROOT={ctx['CODE_ROOT']}, DATA_ROOT={ctx['DATA_ROOT']})")
        else:
            print(f"[INFO] 服务器 {name}: 仅名录占位（缺少 servers.d/{name}.conf 或必需键）")

if errors:
    sys.exit(1)
PY
}

init_config() {
  local cfg_dir created=0 skipped=0
  cfg_dir=$(python3 -B "$DIR/mcp/local_connection.py" config-dir)

  if [ -L "$cfg_dir" ] || { [ -e "$cfg_dir" ] && [ ! -d "$cfg_dir" ]; }; then
    echo "错误: 配置路径不能是符号链接或非目录: $cfg_dir" >&2
    exit 1
  fi
  mkdir -p "$cfg_dir/servers.d"
  chmod 700 "$cfg_dir" "$cfg_dir/servers.d"

  copy_if_missing() {
    local src="$1" dst="$2"
    if [ -e "$dst" ] || [ -L "$dst" ]; then
      echo "[保留] 已存在，跳过: $dst"
      skipped=$((skipped + 1))
    else
      cp "$src" "$dst"
      chmod 600 "$dst"
      echo "[新建] 已生成模板 (0600): $dst"
      created=$((created + 1))
    fi
  }

  copy_if_missing "$DIR/config/examples/remote-ws.conf.example" "$cfg_dir/remote-ws.conf"
  copy_if_missing "$DIR/config/examples/ssh_config.example" "$cfg_dir/ssh_config"

  if ! find "$cfg_dir/servers.d" -maxdepth 1 -name '*.conf' -print -quit | grep -q .; then
    copy_if_missing "$DIR/config/examples/servers.d/4090a.conf.example" "$cfg_dir/servers.d/4090a.conf"
  else
    echo "[保留] servers.d 已有服务器配置文件，跳过示例复制"
  fi

  echo ""
  echo "初始化完成（新建 $created 项，保留 $skipped 项）。"
  echo "下一步："
  echo "  1. 编辑 $cfg_dir/ssh_config（替换真实主机、端口和用户名，勿放密码或私钥）"
  echo "  2. 编辑 $cfg_dir/remote-ws.conf（设置 DEFAULT_SERVER）"
  echo "  3. 按服务器名编辑 $cfg_dir/servers.d/<服务器名>.conf（填写实际 CODE_ROOT/DATA_ROOT/CONDA_ROOT/CONDA_INIT）"
  echo "  4. 运行检查: bash \"$SCRIPT_DIR/init-config.sh\" --check"
}

case "${1:-}" in
  -h|--help)
    usage
    exit 0
    ;;
  --check)
    check_config
    ;;
  "")
    init_config
    ;;
  *)
    echo "未知参数: $1" >&2
    usage >&2
    exit 2
    ;;
esac
