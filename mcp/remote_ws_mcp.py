#!/usr/bin/env python3
"""remote-ws MCP stdio protocol, tool registry and compatibility entry points."""
import json
import os
import sys
import threading

from remote_ws.schemas import (
    ALL_TOOL_SPECS, CWD_ARG, ENV_ARG, GPU_ARG, S, SERVER_ARG, VERBOSE_ARG,
    compact_schema, tool_schema,
)

SERVER_NAME = "remote-ws"
SERVER_VERSION = "0.22.0"
PROTOCOL_VERSIONS = ["2025-06-18", "2025-03-26", "2024-11-05"]

READ_ONLY_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
WRITE_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": True}
TOOL_ANNOTATIONS = {
    "get_guide": READ_ONLY_ANNOTATIONS,
    "connection_query": READ_ONLY_ANNOTATIONS,
    "resource_query": READ_ONLY_ANNOTATIONS,
    "job_query": READ_ONLY_ANNOTATIONS,
    "file_query": READ_ONLY_ANNOTATIONS,
    "download_query": READ_ONLY_ANNOTATIONS,
    "upload_query": READ_ONLY_ANNOTATIONS,
    "shell_query": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False},
    "exec": WRITE_ANNOTATIONS,
    "job_control": WRITE_ANNOTATIONS,
    "workspace_write": WRITE_ANNOTATIONS,
    "download_control": WRITE_ANNOTATIONS,
    "upload_control": WRITE_ANNOTATIONS,
    "shell_control": WRITE_ANNOTATIONS,
}

_RUNTIME_LOCK = threading.Lock()
_RUNTIME_LOADED = False
_LAZY_EXPORTS = frozenset({
    "subprocess", "uuid", "local_connection", "file_tools", "job_tools", "guide_tools",
    "text_tools", "project_tools", "shell_tools", "commands", "config", "transport",
    "uploads", "write_guard", "ToolError",
    "CONNECT_SCRIPT", "HOST_PREFIX", "MAX_OUTPUT", "LimitedText", "bounded_run",
    "connect_cmd", "fmt_result", "not_connected_hint", "truncate",
    "DEFAULTS", "GPU_SCRIPT", "NAME_RE", "conf", "confirm_text", "default_server",
    "env_prelude", "find_write_violations", "qpath", "remote_dir", "resolve_server",
})


def _load_runtime():
    global _RUNTIME_LOADED
    if _RUNTIME_LOADED:
        return
    with _RUNTIME_LOCK:
        if _RUNTIME_LOADED:
            return
        import subprocess as _subprocess
        import uuid as _uuid
        import local_connection as _local_connection
        import file_tools as _file_tools
        import job_tools as _job_tools
        import guide_tools as _guide_tools
        import text_tools as _text_tools
        import project_tools as _project_tools
        import shell_tools as _shell_tools
        from remote_ws import (
            commands as _commands,
            config as _config,
            transport as _transport,
            uploads as _uploads,
            write_guard as _write_guard,
        )
        from remote_ws.validation import ToolError as _ToolError
        globals().update({
            "subprocess": _subprocess,
            "uuid": _uuid,
            "local_connection": _local_connection,
            "file_tools": _file_tools,
            "job_tools": _job_tools,
            "guide_tools": _guide_tools,
            "text_tools": _text_tools,
            "project_tools": _project_tools,
            "shell_tools": _shell_tools,
            "commands": _commands,
            "config": _config,
            "transport": _transport,
            "uploads": _uploads,
            "write_guard": _write_guard,
            "ToolError": _ToolError,
            "CONNECT_SCRIPT": _transport.CONNECT_SCRIPT,
            "HOST_PREFIX": _transport.HOST_PREFIX,
            "MAX_OUTPUT": _transport.MAX_OUTPUT,
            "LimitedText": _transport.LimitedText,
            "bounded_run": _transport.bounded_run,
            "connect_cmd": _transport.connect_cmd,
            "fmt_result": _transport.fmt_result,
            "not_connected_hint": _transport.not_connected_hint,
            "truncate": _transport.truncate,
            "DEFAULTS": _commands.DEFAULTS,
            "GPU_SCRIPT": _commands.GPU_SCRIPT,
            "NAME_RE": _commands.NAME_RE,
            "conf": _commands.conf,
            "confirm_text": _commands.confirm_text,
            "default_server": _commands.default_server,
            "env_prelude": _commands.env_prelude,
            "find_write_violations": _commands.find_write_violations,
            "qpath": _commands.qpath,
            "remote_dir": _commands.remote_dir,
            "resolve_server": _commands.resolve_server,
        })
        _RUNTIME_LOADED = True


def __getattr__(name):
    if name in _LAZY_EXPORTS:
        _load_runtime()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def servers():
    _load_runtime()
    return local_connection.configured_servers()


def ssh_params(host):
    _load_runtime()
    return local_connection.ssh_params(host)


def connected(host):
    _load_runtime()
    return local_connection.is_connected(host)


def ssh_run(name, script, timeout, max_output_chars=None):
    _load_runtime()
    return transport.ssh_run(name, script, timeout, max_output_chars=max_output_chars)


def t_exec(args):
    _load_runtime()
    return commands.t_exec(args, run=ssh_run)


def t_gpus(args):
    _load_runtime()
    return commands.t_gpus(args, run=ssh_run)


def t_conda_envs(args):
    _load_runtime()
    return commands.t_conda_envs(args, run=ssh_run)


def t_resource_query(args):
    _load_runtime()
    return commands.t_resource_query(args, run=ssh_run)


def checked_project(value, required=False):
    _load_runtime()
    return job_tools.checked_project(value, required=required)


def log_dir(project, context=None):
    _load_runtime()
    return job_tools.log_dir(project, context=context)


def t_run_background(args):
    _load_runtime()
    return job_tools.t_run_background(args, run=ssh_run)


def list_jobs(name, limit=5, project=None, context=None):
    _load_runtime()
    return job_tools.list_jobs(name, limit, project, context)


def find_job(name, job, project=None, unique=False, context=None):
    _load_runtime()
    return job_tools.find_job(name, job, project, unique, context)


def t_jobs(args):
    _load_runtime()
    return job_tools.t_jobs(args)


def t_tail_log(args):
    _load_runtime()
    return job_tools.t_tail_log(args)


def t_job_query(args):
    _load_runtime()
    return job_tools.t_job_query(args)


def t_stop_job(args):
    _load_runtime()
    return job_tools.t_stop_job(args)


def t_init_project(args):
    _load_runtime()
    return project_tools.t_init_project(args, run=ssh_run)


def t_connect(args):
    _load_runtime()
    wait = file_tools.integer(args, 'wait_sec', 0, 0, 120)
    name, host = resolve_server(args.get("server"))
    if connected(host):
        return f"{host}: connected（复用）"
    try:
        if wait == 0:
            state = local_connection.request_login(name)
            return f'{host}: {state}'
        local_connection.ensure_connected(name, timeout=wait)
    except local_connection.LoginError as e:
        raise ToolError(str(e)) from e
    return f"{host}: connected"


def t_diagnose(args):
    _load_runtime()
    name, _ = resolve_server(args.get("server"))
    timeout = max(1, min(int(args.get("timeout_sec") or 3), 10))
    report = local_connection.diagnose(name, timeout=timeout)
    return (f"state: {report['state']}\nserver: {report['server']}\n"
            f"endpoint: {report['endpoint']}\n{report['summary']}")


def t_status(args):
    _load_runtime()
    verbose = file_tools.verbosity(args)
    all_servers = args.get('all', False)
    if type(all_servers) is not bool:
        raise ToolError('all 必须是布尔值')
    try:
        values = config.read_config()
    except local_connection.LoginError as error:
        raise ToolError(str(error)) from error
    version = values.get('FORMAT_VERSION', '1')
    default = (os.environ.get('REMOTE_WS_SERVER') or values.get('DEFAULT_SERVER') or '').strip()
    if default.startswith(HOST_PREFIX):
        default = default[len(HOST_PREFIX):]
    if all_servers:
        server_names = servers()
        if not server_names:
            raise ToolError(f"ssh_config 里没有配置任何 {HOST_PREFIX}<名字> 服务器，无法列出状态。")
    else:
        server_names = [resolve_server(args.get('server'))[0]]
    lines = [f"default: {default or '(未配置 DEFAULT_SERVER/REMOTE_WS_SERVER)'}"]
    if all_servers and default not in server_names:
        lines.append(f"⚠️ 默认服务器无效，调用其他工具时请显式指定 server（可选: {', '.join(server_names)}）")
    if verbose:
        if version != '3':
            c = conf()
            lines += [f"{k}={c[k]}" for k in ('CODE_ROOT', 'DATA_ROOT', 'CONDA_ROOT')]
        elif not all_servers:
            try:
                ctx = config.resolve_context(server_names[0], allow_unconfigured=True)
            except local_connection.LoginError as error:
                raise ToolError(str(error)) from error
            if ctx.get('CONFIGURED'):
                lines += [f"{k}={ctx[k]}" for k in ('CODE_ROOT', 'DATA_ROOT', 'CONDA_ROOT')]
            else:
                lines.append(f"config: {server_names[0]} 未配置（v3 独立配置缺失）")
    for sname in server_names:
        host = HOST_PREFIX + sname
        if connected(host):
            state = "session_present"
        elif local_connection.login_busy(host):
            state = "login_pending"
        else:
            state = "needs_login"
        endpoint = ''
        if verbose:
            p = ssh_params(host)
            endpoint = f" {p.get('user', '?')}@{p.get('hostname', '?')}:{p.get('port', '?')}"
        lines.append(f"{sname}: {state}{endpoint}")
    return "\n".join(lines)


def t_connection_query(args):
    _load_runtime()
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    action = args.get('action')
    branches = {
        'status': (dict(server=str, all=bool, verbose=bool), t_status),
        'diagnose': (dict(server=str, timeout_sec=int), t_diagnose),
    }
    if not isinstance(action, str) or action not in branches:
        raise ToolError("action 必须是 status 或 diagnose")
    properties, handler = branches[action]
    payload = {key: value for key, value in args.items() if key != 'action'}
    commands.validate_arguments(payload, properties)
    return handler(payload)


def t_job_control(args):
    _load_runtime()
    return job_tools.t_job_control(args, run=ssh_run)


def t_file_query(args):
    _load_runtime()
    return file_tools.file_query(args)


def t_workspace_write(args):
    _load_runtime()
    return file_tools.workspace_write(args)


def t_download_query(args):
    _load_runtime()
    return file_tools.download_query(args)


def t_download_control(args):
    _load_runtime()
    return file_tools.download_control(args)


def t_upload_query(args):
    _load_runtime()
    return uploads.upload_query(args)


def t_upload_control(args):
    _load_runtime()
    return uploads.upload_control(args)


def t_shell_query(args):
    _load_runtime()
    return shell_tools.shell_query(args)


def t_shell_control(args):
    _load_runtime()
    return shell_tools.shell_control(args)


def t_get_guide(args):
    _load_runtime()
    return guide_tools.get_guide(args)


_TOOL_HANDLERS = {
    "connection_query": t_connection_query,
    "exec": t_exec,
    "job_query": t_job_query,
    "job_control": t_job_control,
    "resource_query": t_resource_query,
    "file_query": t_file_query,
    "workspace_write": t_workspace_write,
    "download_query": t_download_query,
    "download_control": t_download_control,
    "upload_query": t_upload_query,
    "upload_control": t_upload_control,
    "shell_query": t_shell_query,
    "shell_control": t_shell_control,
    "get_guide": t_get_guide,
}
TOOLS = [(name, _TOOL_HANDLERS[name], description, schema)
         for name, description, schema in ALL_TOOL_SPECS]
TOOL_MAP = {name: fn for name, fn, _, _ in TOOLS}


SEND_LOCK = threading.Lock()
MAX_CONCURRENT_REQUESTS = 6
INLINE_METHODS = {"initialize", "ping", "tools/list"}
INLINE_TOOLS = {"get_guide"}


def send(msg):
    payload = json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n"
    with SEND_LOCK:
        sys.stdout.write(payload)
        sys.stdout.flush()


def handle(req):
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {}
    if method == "initialize":
        v = params.get("protocolVersion")
        return {"protocolVersion": v if v in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": "密码仅用户在终端输入，不索取/保存；禁装服务器组件。写限所选服务器授权 CODE_ROOT/DATA_ROOT/临时目录；越界先获准，再同参 confirmed=true。超时/断线/部分失败状态不确定，先查任务/日志/文件，勿重复执行。任务按项目，下载按 REMOTE_WS_TASK 隔离（默认 default 共享池），同 TASK 可并行，resume 仅锁定下载 ID；勿关闭共享 SSH。"}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [
            {"name": n, "description": d, "inputSchema": s, "annotations": TOOL_ANNOTATIONS[n]}
            for n, _, d, s in TOOLS
        ]}
    if method == "tools/call":
        name = params.get("name")
        fn = TOOL_MAP.get(name)
        if not fn:
            raise LookupError(f"unknown tool: {name}")
        _load_runtime()
        try:
            arguments = params.get('arguments', {})
            if not isinstance(arguments, dict):
                raise ToolError("arguments 必须是对象")
            res = fn(arguments)
            text, is_error = res if isinstance(res, tuple) else (res, False)
        except (ToolError, file_tools.FileToolError, local_connection.LoginError) as e:
            text, is_error = str(e), True
        except subprocess.TimeoutExpired as e:
            text, is_error = f"本地子进程超时: {e}", True
        except Exception as e:  # noqa: BLE001
            text, is_error = f"{type(e).__name__}: {e}", True
        return {"content": [{"type": "text", "text": text}], "isError": is_error}
    if rid is None:
        return None
    raise LookupError(f"method not found: {method}")


def _should_run_inline(req):
    if req.get("id") is None:
        return True
    method = req.get("method")
    if method in INLINE_METHODS:
        return True
    if method == "tools/call":
        params = req.get("params")
        if not isinstance(params, dict):
            return True
        name = params.get("name")
        return name in INLINE_TOOLS or name not in TOOL_MAP
    return True


def _dispatch_request(req):
    rid = req.get("id")
    try:
        result = handle(req)
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "result": result if result is not None else {}})
    except LookupError as e:
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": str(e)}})
    except Exception as e:  # noqa: BLE001
        if rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}})


def _keepalive_interval():
    raw = os.environ.get("REMOTE_WS_KEEPALIVE_SEC", "").strip()
    if not raw or raw == "0":
        return 0
    try:
        value = int(raw)
    except ValueError:
        return 0
    return max(30, min(value, 3600)) if value > 0 else 0


def _start_keepalive_thread(interval, stop_event):
    def loop():
        while not stop_event.wait(interval):
            try:
                _load_runtime()
                local_connection.keepalive_active_sessions()
            except Exception:  # noqa: BLE001
                pass
    thread = threading.Thread(target=loop, name="remote-ws-keepalive", daemon=True)
    thread.start()
    return thread


def main():
    executor = None
    keepalive_stop = None
    interval = _keepalive_interval()
    if interval > 0:
        keepalive_stop = threading.Event()
        _start_keepalive_thread(interval, keepalive_stop)
    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError:
                send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                continue
            if not isinstance(req, dict):
                send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
                continue
            if _should_run_inline(req):
                _dispatch_request(req)
            else:
                if executor is None:
                    import concurrent.futures as _futures
                    executor = _futures.ThreadPoolExecutor(
                        max_workers=MAX_CONCURRENT_REQUESTS,
                        thread_name_prefix="remote-ws-rpc",
                    )
                executor.submit(_dispatch_request, req)
    finally:
        if keepalive_stop is not None:
            keepalive_stop.set()
        if executor is not None:
            executor.shutdown(wait=True)
        worker_pool = sys.modules.get("remote_ws.worker_pool")
        if worker_pool is not None:
            try:
                worker_pool.shutdown_all()
            except Exception:  # noqa: BLE001
                pass
        shell_mod = sys.modules.get("remote_ws.shell_sessions")
        if shell_mod is not None:
            try:
                shell_mod.shutdown_all()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    main()
