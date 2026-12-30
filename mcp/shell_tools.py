"""MCP tool adapters for persistent interactive SSH PTY sessions."""
import json
import re
import shlex

import local_connection
from remote_ws import commands, config, transport
from remote_ws.validation import FileToolError, ToolError

SESSION_ID_RE = re.compile(r"^sh_[0-9a-f]{8}$")
PASSWORD_PROMPT_ERROR = (
    "检测到密码/口令提示：绝不通过 MCP 输入密码；"
    "请发送 keys=['ctrl-c'] 取消，或由用户在独立终端手动操作。"
)

MAX_TEXT_CHARS = 65536
MAX_EXPECT_CHARS = 256
MAX_KEYS_COUNT = 32
DEFAULT_COLS = 160
DEFAULT_ROWS = 48
DEFAULT_OPEN_WAIT_MS = 1500
DEFAULT_WRITE_WAIT_MS = 2000
DEFAULT_READ_WAIT_MS = 0
DEFAULT_IDLE_MS = 250
DEFAULT_MAX_CHARS = 4000


def _sessions():
    from remote_ws import shell_sessions
    return shell_sessions


def _dump(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _validate_branch_args(args, properties, required=(), *, label):
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    invalid = set(args) - set(properties)
    if invalid:
        raise ToolError(f"{label} 不允许参数: {', '.join(sorted(invalid))}")
    for key in required:
        if key not in args:
            raise ToolError(f"{label} 缺少必填参数: {key}")
    labels = {str: "字符串", int: "整数", bool: "布尔值", list: "列表"}
    for key, value in args.items():
        expected = properties[key]
        if type(value) is not expected:
            raise ToolError(f"{key} 必须是{labels[expected]}")


def _int_range(args, key, default, lo, hi):
    if key not in args:
        return default
    value = args[key]
    if not lo <= value <= hi:
        raise ToolError(f"{key} 必须是 {lo}–{hi} 的整数")
    return value


def _require_session_id(args):
    session_id = args["session_id"]
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ToolError("session_id 格式无效，须为 sh_ 加 8 位小写十六进制字符")
    return session_id


def _validate_expect(args):
    if "expect" not in args:
        return None
    expect = args["expect"]
    if not 1 <= len(expect) <= MAX_EXPECT_CHARS or "\x00" in expect:
        raise ToolError(f"expect 必须是 1–{MAX_EXPECT_CHARS} 字符且不含空字节")
    return expect


def _validate_no_nul(value, key):
    if "\x00" in value:
        raise ToolError(f"{key} 不能包含空字节")
    return value


def _validate_server_arg(args):
    if "server" not in args:
        return None
    server = _validate_no_nul(args["server"], "server").strip()
    if not server:
        raise ToolError("server 不能为空")
    return server


def _call_session(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ToolError:
        raise
    except KeyError as error:
        detail = error.args[0] if error.args else str(error)
        raise ToolError(f"交互会话不存在或已关闭: {detail}") from error
    except (ValueError, LookupError) as error:
        raise ToolError(str(error)) from error


def _resolve_server_name(server):
    try:
        return local_connection.resolve_server(server)
    except local_connection.LoginError as error:
        raise ToolError(str(error)) from error


def _resolve_context(server):
    try:
        return config.resolve_context(server)
    except local_connection.LoginError as error:
        raise ToolError(str(error)) from error


def _ensure_login(server):
    try:
        transport.ensure_login(server)
    except (FileToolError, local_connection.LoginError) as error:
        raise ToolError(str(error)) from error


def _build_startup_script(rdir, prelude, command):
    err_msg = shlex.quote(f"remote-ws: 目录不存在: {rdir}")
    lines = [
        "export TERM=xterm-256color",
        f"cd {commands.qpath(rdir)} || {{ echo {err_msg} >&2; exit 97; }}",
    ] + list(prelude)
    if command:
        lines.append(f"exec bash -c {shlex.quote(command)}")
    else:
        lines.append('exec "${SHELL:-/bin/bash}" --norc -i')
    return "\n".join(lines)


def build_ssh_pty_command(server, startup_script):
    """Build an ssh -tt argv over the shared ControlMaster without closing it."""
    return local_connection.ssh_args() + [
        "-tt",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        transport.HOST_PREFIX + server,
        "bash -c " + shlex.quote(startup_script),
    ]


def _handle_list(args):
    _validate_branch_args(args, dict(action=str, server=str), ("action",), label="action=list")
    server = _validate_server_arg(args)
    resolved = _resolve_server_name(server) if server is not None else None
    rows = _call_session(_sessions().list_sessions, server=resolved)
    return _dump({"sessions": rows})


def _handle_read(args):
    _validate_branch_args(
        args,
        dict(
            action=str,
            session_id=str,
            cursor=int,
            max_chars=int,
            tail=bool,
            raw=bool,
            wait_ms=int,
            idle_ms=int,
            expect=str,
        ),
        ("action", "session_id"),
        label="action=read",
    )
    session_id = _require_session_id(args)
    tail = args.get("tail", False)
    cursor = args.get("cursor")
    if cursor is not None:
        if cursor < 0:
            raise ToolError("cursor 必须是非负整数")
        if tail:
            raise ToolError("cursor 与 tail=true 不能同时使用")
    max_chars = _int_range(args, "max_chars", DEFAULT_MAX_CHARS, 256, 20000)
    raw = args.get("raw", False)
    wait_ms = _int_range(args, "wait_ms", DEFAULT_READ_WAIT_MS, 0, 30000)
    idle_ms = _int_range(args, "idle_ms", DEFAULT_IDLE_MS, 0, 5000)
    expect = _validate_expect(args)
    result = _call_session(
        _sessions().read_session,
        session_id,
        cursor=cursor,
        max_chars=max_chars,
        tail=tail,
        raw=raw,
        wait_ms=wait_ms,
        idle_ms=idle_ms,
        expect=expect,
    )
    return _dump(result)


def shell_query(args):
    """Query persistent interactive SSH PTY sessions (list/read)."""
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    action = args.get("action")
    if type(action) is not str or action not in ("list", "read"):
        raise ToolError("action 必须是 list 或 read")
    if action == "list":
        return _handle_list(args)
    return _handle_read(args)


def _handle_open(args):
    _validate_branch_args(
        args,
        dict(
            action=str,
            server=str,
            command=str,
            cwd=str,
            conda_env=str,
            gpus=str,
            cols=int,
            rows=int,
            wait_ms=int,
            idle_ms=int,
            expect=str,
            max_chars=int,
            confirmed=bool,
        ),
        ("action",),
        label="action=open",
    )
    server = _validate_server_arg(args)
    command = None
    if "command" in args:
        raw_cmd = _validate_no_nul(args["command"], "command").strip()
        if not raw_cmd:
            raise ToolError("command 不能为空")
        command = raw_cmd
    cwd = _validate_no_nul(args["cwd"], "cwd") if "cwd" in args else None
    conda_env = _validate_no_nul(args["conda_env"], "conda_env") if "conda_env" in args else None
    gpus = _validate_no_nul(args["gpus"], "gpus") if "gpus" in args else None
    cols = _int_range(args, "cols", DEFAULT_COLS, 20, 500)
    rows = _int_range(args, "rows", DEFAULT_ROWS, 5, 200)
    wait_ms = _int_range(args, "wait_ms", DEFAULT_OPEN_WAIT_MS, 0, 30000)
    idle_ms = _int_range(args, "idle_ms", DEFAULT_IDLE_MS, 0, 5000)
    max_chars = _int_range(args, "max_chars", DEFAULT_MAX_CHARS, 256, 20000)
    expect = _validate_expect(args)
    confirmed = args.get("confirmed", False)

    context = _resolve_context(server)
    name = context["SERVER"]
    rdir = commands.remote_dir(cwd, context)
    prelude = commands.env_prelude(conda_env, gpus, name, context)

    viol = []
    if command is not None:
        viol = commands.find_write_violations(command, rdir, conda_env, context)
        if viol and confirmed is not True:
            raise ToolError(commands.confirm_text(viol))

    _ensure_login(name)
    startup = _build_startup_script(rdir, prelude, command)
    ssh_cmd = build_ssh_pty_command(name, startup)
    result = _call_session(
        _sessions().open_session,
        name,
        ssh_cmd,
        cols=cols,
        rows=rows,
        cwd=rdir,
        conda_env=conda_env,
        context=context,
        wait_ms=wait_ms,
        idle_ms=idle_ms,
        expect=expect,
        max_chars=max_chars,
    )
    if viol and isinstance(result, dict):
        result = dict(result)
        result["confirmed_warning"] = f"⚠️ 用户已确认越界写操作: {'；'.join(viol)}"
    return _dump(result)


def _handle_write(args):
    _validate_branch_args(
        args,
        dict(
            action=str,
            session_id=str,
            text=str,
            keys=list,
            raw=bool,
            wait_ms=int,
            idle_ms=int,
            expect=str,
            max_chars=int,
            confirmed=bool,
        ),
        ("action", "session_id"),
        label="action=write",
    )
    session_id = _require_session_id(args)
    has_text = "text" in args
    has_keys = "keys" in args
    if not has_text and not has_keys:
        raise ToolError("action=write 至少须提供 text 或 keys 之一")

    text = None
    if has_text:
        text = args["text"]
        if "\x00" in text:
            raise ToolError("text 不能包含空字节")
        if len(text) > MAX_TEXT_CHARS:
            raise ToolError(f"text 长度不能超过 {MAX_TEXT_CHARS} 字符")

    keys = None
    if has_keys:
        keys = args["keys"]
        if not 1 <= len(keys) <= MAX_KEYS_COUNT:
            raise ToolError(f"keys 须含 1–{MAX_KEYS_COUNT} 个键名")
        for item in keys:
            if type(item) is not str or not item or "\x00" in item:
                raise ToolError("keys 的每项必须是非空且不含空字节的字符串")

    raw = args.get("raw", False)
    wait_ms = _int_range(args, "wait_ms", DEFAULT_WRITE_WAIT_MS, 0, 30000)
    idle_ms = _int_range(args, "idle_ms", DEFAULT_IDLE_MS, 0, 5000)
    max_chars = _int_range(args, "max_chars", DEFAULT_MAX_CHARS, 256, 20000)
    expect = _validate_expect(args)
    confirmed = args.get("confirmed", False)

    sessions = _sessions()
    meta = _call_session(sessions.get_session_meta, session_id)
    if meta.get("password_prompt") and text:
        raise ToolError(PASSWORD_PROMPT_ERROR)

    viol = []
    if text is not None and not raw:
        viol = commands.find_write_violations(
            text, meta["cwd"], meta.get("conda_env"), meta["context"]
        )
        if viol and confirmed is not True:
            raise ToolError(commands.confirm_text(viol))

    result = _call_session(
        sessions.write_session,
        session_id,
        text=text,
        keys=keys,
        raw=raw,
        wait_ms=wait_ms,
        idle_ms=idle_ms,
        expect=expect,
        max_chars=max_chars,
    )
    if viol and isinstance(result, dict):
        result = dict(result)
        result["confirmed_warning"] = f"⚠️ 用户已确认越界写操作: {'；'.join(viol)}"
    return _dump(result)


def _handle_resize(args):
    _validate_branch_args(
        args,
        dict(action=str, session_id=str, cols=int, rows=int),
        ("action", "session_id", "cols", "rows"),
        label="action=resize",
    )
    session_id = _require_session_id(args)
    cols = _int_range(args, "cols", DEFAULT_COLS, 20, 500)
    rows = _int_range(args, "rows", DEFAULT_ROWS, 5, 200)
    result = _call_session(_sessions().resize_session, session_id, cols, rows)
    return _dump(result)


def _handle_close(args):
    _validate_branch_args(
        args,
        dict(action=str, session_id=str),
        ("action", "session_id"),
        label="action=close",
    )
    session_id = _require_session_id(args)
    result = _call_session(_sessions().close_session, session_id)
    return _dump(result)


def shell_control(args):
    """Manage persistent interactive SSH PTY sessions (open/write/resize/close)."""
    if not isinstance(args, dict):
        raise ToolError("arguments 必须是对象")
    action = args.get("action")
    if type(action) is not str:
        raise ToolError("action 必须是 open、write、resize 或 close")
    handlers = {
        "open": _handle_open,
        "write": _handle_write,
        "resize": _handle_resize,
        "close": _handle_close,
    }
    handler = handlers.get(action)
    if handler is None:
        raise ToolError("action 必须是 open、write、resize 或 close")
    return handler(args)
