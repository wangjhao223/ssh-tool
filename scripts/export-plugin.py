#!/usr/bin/env python3
"""Export a clean, standalone Antigravity plugin bundle from ssh-tool (Plan B).

By default, writes to a staging directory (<repo>/dist/remote-ws-plugin) and
runs offline verification without installing into ~/.gemini/config/plugins/.
Pass --install only when you explicitly want to sync into the live plugins dir.
"""
import argparse
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SRC = REPO_ROOT / "plugin"
RUNTIME_ITEMS = (
    "mcp",
    "scripts",
    "docs/topics",
    "config/examples",
    "keepalive.sh",
    "Connect.cmd",
)
SLIM_EAGER_TOOLS = (
    "exec",
    "file_query",
    "workspace_write",
)
CORE_EAGER_TOOLS = (
    "exec",
    "file_query",
    "workspace_write",
    "resource_query",
    "job_query",
    "job_control",
)
LAZY_ONLY_TOOLS = (
    "get_guide",
    "connection_query",
    "download_query",
    "download_control",
    "upload_query",
    "upload_control",
    "shell_query",
    "shell_control",
)
ALL_TOOLS = CORE_EAGER_TOOLS + LAZY_ONLY_TOOLS
ALLOWED_PLUGIN_FIELDS = {
    "name",
    "displayName",
    "version",
    "description",
    "logo",
    "suggestedPrompts",
    "author",
    "homepage",
    "repository",
    "disabled",
}
EXCLUDED_RUNTIME_SCRIPTS = {"export-plugin.py"}


def _should_skip(name: str) -> bool:
    return (
        ":Zone.Identifier" in name
        or name.endswith(".pyc")
        or name == "__pycache__"
        or name in EXCLUDED_RUNTIME_SCRIPTS
    )


def _copy_runtime(dst: Path) -> int:
    copied = 0
    for rel in RUNTIME_ITEMS:
        src_path = REPO_ROOT / rel
        if not src_path.exists():
            raise FileNotFoundError(f"Missing required runtime asset: {src_path}")
        if src_path.is_file():
            target = dst / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, target)
            copied += 1
        else:
            for root, dirs, files in os.walk(src_path):
                dirs[:] = [d for d in sorted(dirs) if d != "__pycache__"]
                rel_root = Path(root).relative_to(REPO_ROOT)
                (dst / rel_root).mkdir(parents=True, exist_ok=True)
                for fname in sorted(files):
                    if _should_skip(fname):
                        continue
                    shutil.copy2(Path(root) / fname, dst / rel_root / fname)
                    copied += 1
    return copied


def _copy_plugin_shell(dst: Path, include_hook: bool) -> int:
    copied = 0
    for root, dirs, files in os.walk(PLUGIN_SRC):
        dirs[:] = [d for d in sorted(dirs) if d != "__pycache__"]
        rel_root = Path(root).relative_to(PLUGIN_SRC)
        if not include_hook and (rel_root == Path("hooks") or "hooks" in rel_root.parts):
            continue
        for fname in sorted(files):
            if _should_skip(fname):
                continue
            if not include_hook and rel_root == Path(".") and fname == "hooks.json":
                continue
            target = dst / rel_root / fname
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(root) / fname, target)
            copied += 1
    return copied


def default_python_command() -> str:
    sys_py = Path("/usr/bin/python3")
    if sys_py.is_file() and os.access(sys_py, os.X_OK):
        return str(sys_py)
    return "python3"


def build_mcp_config(
    tool_profile: str,
    wsl_gui: bool,
    socket_scope: str,
    python_command: str | None = None,
    keepalive_sec: int = 300,
    entry_script: str = "${PLUGIN_ROOT}/mcp/remote_ws_mcp.py",
) -> dict:
    if keepalive_sec < 0 or (0 < keepalive_sec < 30) or keepalive_sec > 3600:
        raise ValueError("keepalive_sec must be 0 (disabled) or between 30 and 3600")
    env = {}
    if wsl_gui:
        env["REMOTE_WS_LOGIN_GUI"] = "1"
    if socket_scope == "config":
        env["REMOTE_WS_SOCKET_SCOPE"] = "config"
    if keepalive_sec > 0:
        env["REMOTE_WS_KEEPALIVE_SEC"] = str(keepalive_sec)
    server_cfg = {
        "command": python_command or default_python_command(),
        "args": ["-B", "-u", entry_script],
    }
    if env:
        server_cfg["env"] = env
    if tool_profile == "slim-eager":
        server_cfg["tools"] = {name: {"eager": True} for name in SLIM_EAGER_TOOLS}
    elif tool_profile == "core-eager":
        server_cfg["tools"] = {name: {"eager": True} for name in CORE_EAGER_TOOLS}
    elif tool_profile == "all-eager":
        server_cfg["tools"] = {name: {"eager": True} for name in ALL_TOOLS}
    elif tool_profile != "lazy":
        raise ValueError(f"Unsupported tool profile: {tool_profile}")
    return {"mcpServers": {"ssh": server_cfg}}


def _ensure_executable(dst: Path) -> None:
    for rel in ("scripts/connect.sh", "scripts/init-config.sh", "keepalive.sh", "hooks/session-start.sh"):
        path = dst / rel
        if path.is_file():
            mode = path.stat().st_mode
            path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _read_server_version(mcp_entry: Path) -> str:
    text = mcp_entry.read_text(encoding="utf-8")
    match = re.search(r'^SERVER_VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise RuntimeError(f"Cannot locate SERVER_VERSION in {mcp_entry}")
    return match.group(1)


def verify_bundle(bundle_dir: Path, include_hook: bool) -> dict:
    manifest = json.loads((bundle_dir / "plugin.json").read_text(encoding="utf-8"))
    unknown_fields = set(manifest) - ALLOWED_PLUGIN_FIELDS
    if unknown_fields:
        raise RuntimeError(f"plugin.json contains unsupported fields: {sorted(unknown_fields)}")
    server_version = _read_server_version(bundle_dir / "mcp" / "remote_ws_mcp.py")
    if manifest.get("version") != server_version:
        raise RuntimeError(f"plugin.json version {manifest.get('version')!r} != SERVER_VERSION {server_version!r}")

    mcp_cfg = json.loads((bundle_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["ssh"]
    if Path(srv.get("command", "")).name != "python3" or "-B" not in srv.get("args", []):
        raise RuntimeError("mcp_config.json must invoke python3 with -B")

    for forbidden in ("tests", ".kimi-code", ".git"):
        if (bundle_dir / forbidden).exists():
            raise RuntimeError(f"Bundle contains forbidden path: {forbidden}")
    bad_files = []
    for root, dirs, files in os.walk(bundle_dir):
        if "__pycache__" in dirs:
            bad_files.append(str(Path(root) / "__pycache__"))
        for fname in files:
            if ":Zone.Identifier" in fname or fname.endswith(".pyc"):
                bad_files.append(str(Path(root) / fname))
    if bad_files:
        raise RuntimeError(f"Bundle contains stray artifacts: {bad_files[:5]}")

    for rel in ("scripts/connect.sh", "scripts/init-config.sh", "keepalive.sh"):
        subprocess.run(["bash", "-n", str(bundle_dir / rel)], check=True, capture_output=True, text=True)
    if include_hook:
        hooks_cfg = json.loads((bundle_dir / "hooks.json").read_text(encoding="utf-8"))
        if not hooks_cfg:
            raise RuntimeError("hooks.json is empty")
        hook_script = bundle_dir / "hooks" / "session-start.sh"
        subprocess.run(["bash", "-n", str(hook_script)], check=True, capture_output=True, text=True)
        with tempfile.TemporaryDirectory(prefix="remote-ws-hook-verify-") as tmp:
            hook_env = {
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": tmp,
                "REMOTE_WS_CONFIG_DIR": str(Path(tmp) / "absent-config"),
            }
            res = subprocess.run(
                ["bash", str(hook_script)],
                input="{}",
                text=True,
                capture_output=True,
                env=hook_env,
                timeout=5,
                check=True,
            )
            if json.loads(res.stdout.strip()) != {}:
                raise RuntimeError(f"session-start.sh returned unexpected JSON: {res.stdout!r}")

    with tempfile.TemporaryDirectory(prefix="remote-ws-mcp-verify-") as tmp:
        verify_env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": tmp,
            "REMOTE_WS_CONFIG_DIR": str(Path(tmp) / "absent-config"),
            "REMOTE_WS_STATE_DIR": str(Path(tmp) / "state"),
            "REMOTE_WS_DOWNLOAD_ROOT": str(Path(tmp) / "downloads"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_guide", "arguments": {}}},
        ]
        proc = subprocess.run(
            [sys.executable, "-B", "-u", str(bundle_dir / "mcp" / "remote_ws_mcp.py")],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            text=True,
            capture_output=True,
            env=verify_env,
            timeout=10,
            check=True,
        )
        if proc.stderr:
            raise RuntimeError(f"MCP stderr not empty: {proc.stderr}")
        resps = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        if len(resps) != 3:
            raise RuntimeError(f"Expected 3 JSON-RPC responses, got {len(resps)}")
        if resps[0]["result"]["serverInfo"]["version"] != server_version:
            raise RuntimeError("MCP initialize version mismatch")
        tools = resps[1]["result"]["tools"]
        if len(tools) != 14 or {t["name"] for t in tools} != set(ALL_TOOLS):
            raise RuntimeError(f"Unexpected tool set: {[t['name'] for t in tools]}")
        if any("annotations" not in t for t in tools):
            raise RuntimeError("One or more tools are missing MCP annotations")
        guide_res = resps[2]["result"]
        if guide_res.get("isError"):
            raise RuntimeError(f"get_guide index failed: {guide_res}")
        guide_topics = json.loads(guide_res["content"][0]["text"])["topics"]
        if len(guide_topics) != 10:
            raise RuntimeError(f"Expected 10 guide topics, got {len(guide_topics)}")

    if any("__pycache__" in dirs for _, dirs, _ in os.walk(bundle_dir)):
        raise RuntimeError("Verification generated __pycache__ inside bundle")

    return {
        "name": manifest["name"],
        "version": server_version,
        "tools": len(ALL_TOOLS),
        "eagerTools": sorted(srv.get("tools", {}).keys()),
        "keepaliveSec": int(srv.get("env", {}).get("REMOTE_WS_KEEPALIVE_SEC", "0")),
        "hookIncluded": include_hook,
    }


def _write_project_template(staging: Path, target_bundle: Path, template_mcp_cfg: dict) -> int:
    tpl_plugin = staging / "template" / ".agents" / "plugins" / "remote-ws"
    tpl_plugin.mkdir(parents=True, exist_ok=True)
    copied = 0
    for rel in (
        "plugin.json",
        "rules/AGENTS.md",
        "skills/remote-ws/SKILL.md",
        "skills/remote-ws/references/setup.md",
    ):
        src = PLUGIN_SRC / rel
        dst = tpl_plugin / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied += 1
    (tpl_plugin / "mcp_config.json").write_text(
        json.dumps(template_mcp_cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return copied + 1


def export_plugin(
    output_dir: Path,
    *,
    tool_profile: str = "slim-eager",
    wsl_gui: bool = True,
    socket_scope: str = "tool",
    include_hook: bool = False,
    keepalive_sec: int = 300,
    python_command: str | None = None,
    include_project_template: bool = False,
    verify: bool = True,
) -> dict:
    resolved = output_dir.expanduser().resolve()
    if resolved == Path("/") or resolved == REPO_ROOT or REPO_ROOT in resolved.parents and resolved == REPO_ROOT / "mcp":
        raise ValueError(f"Refusing unsafe export target: {resolved}")
    resolved.parent.mkdir(parents=True, exist_ok=True)

    staging = Path(tempfile.mkdtemp(prefix=".remote-ws-export-", dir=str(resolved.parent)))
    try:
        runtime_count = _copy_runtime(staging)
        shell_count = _copy_plugin_shell(staging, include_hook=include_hook)
        mcp_cfg = build_mcp_config(
            tool_profile=tool_profile,
            wsl_gui=wsl_gui,
            socket_scope=socket_scope,
            python_command=python_command,
            keepalive_sec=keepalive_sec,
        )
        (staging / "mcp_config.json").write_text(
            json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        template_count = 0
        if include_project_template:
            tpl_cfg = build_mcp_config(
                tool_profile=tool_profile,
                wsl_gui=wsl_gui,
                socket_scope=socket_scope,
                python_command=python_command,
                keepalive_sec=keepalive_sec,
                entry_script=str(resolved / "mcp" / "remote_ws_mcp.py"),
            )
            template_count = _write_project_template(staging, resolved, tpl_cfg)
        _ensure_executable(staging)
        summary = verify_bundle(staging, include_hook=include_hook) if verify else {}

        backup = None
        if resolved.exists():
            backup = Path(tempfile.mkdtemp(prefix=".remote-ws-old-", dir=str(resolved.parent)))
            backup.rmdir()
            os.replace(resolved, backup)
        try:
            os.replace(staging, resolved)
        except BaseException:
            if backup and backup.exists() and not resolved.exists():
                os.replace(backup, resolved)
            raise
        if backup and backup.exists():
            shutil.rmtree(backup)
        return {
            "output": str(resolved),
            "runtimeFiles": runtime_count,
            "pluginFiles": shell_count + 1,
            "templateFiles": template_count,
            "verified": verify,
            **summary,
        }
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Export a clean Antigravity plugin bundle for remote-ws (Plan B)."
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument(
        "--output",
        type=Path,
        default=REPO_ROOT / "dist" / "remote-ws-plugin",
        help="Staging output directory (default: dist/remote-ws-plugin).",
    )
    target.add_argument(
        "--install",
        action="store_true",
        help="Install directly into ~/.gemini/config/plugins/remote-ws.",
    )
    parser.add_argument(
        "--tool-profile",
        choices=("slim-eager", "core-eager", "all-eager", "lazy"),
        default="slim-eager",
        help="MCP tool eager/lazy profile (default: slim-eager: 3 hot tools eager + 11 lazy).",
    )
    gui = parser.add_mutually_exclusive_group()
    gui.add_argument("--wsl-gui", dest="wsl_gui", action="store_true", default=True,
                     help="Enable REMOTE_WS_LOGIN_GUI=1 for WSL popup login (default).")
    gui.add_argument("--no-wsl-gui", dest="wsl_gui", action="store_false",
                     help="Disable WSL popup login and fall back to manual connect command.")
    parser.add_argument(
        "--socket-scope",
        choices=("tool", "config"),
        default="tool",
        help="SSH ControlMaster socket isolation scope (default: tool).",
    )
    parser.add_argument(
        "--keepalive-sec",
        type=int,
        default=300,
        help="Built-in MCP multi-server keepalive & dead-socket cleanup interval in seconds (0 disables, 30-3600; default: 300).",
    )
    hook = parser.add_mutually_exclusive_group()
    hook.add_argument("--include-hook", dest="include_hook", action="store_true", default=False,
                      help="Also include disabled-by-default SessionStart keepalive hook.")
    hook.add_argument("--no-hook", dest="include_hook", action="store_false",
                      help="Omit hooks.json and hooks/session-start.sh (default).")
    parser.add_argument(
        "--python",
        dest="python_command",
        default=None,
        help="Python executable for mcp_config.json (default: /usr/bin/python3 when available, to ensure os.pidfd_open).",
    )
    parser.add_argument(
        "--with-project-template",
        action="store_true",
        default=False,
        help="Also emit template/.agents/plugins/remote-ws/ referencing the exported bundle's MCP entry.",
    )
    parser.add_argument("--no-verify", dest="verify", action="store_false", default=True,
                        help="Skip post-export offline smoke verification.")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    target = Path.home() / ".gemini" / "config" / "plugins" / "remote-ws" if args.install else args.output
    result = export_plugin(
        target,
        tool_profile=args.tool_profile,
        wsl_gui=args.wsl_gui,
        socket_scope=args.socket_scope,
        include_hook=args.include_hook,
        keepalive_sec=args.keepalive_sec,
        python_command=args.python_command,
        include_project_template=args.with_project_template,
        verify=args.verify,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
