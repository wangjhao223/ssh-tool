"""Upload source validation, detached launch and request handlers."""
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import config, transport
from .paths import request_path, roots_config
from .upload_state import (
    ACTIVE,
    ROW_KEYS,
    STATES,
    active_lock,
    alive,
    atomic_state,
    busy_report,
    integer,
    jobs_dir,
    load_state,
    pid_identity,
    report,
    report_state,
    safe_local_source,
    task_path,
    verbosity,
)
from .validation import FileToolError


MAX_TEXT = 24000


def start_worker(state, lock_fd):
    state.update(
        launcher_pid=os.getpid(),
        launcher_token=pid_identity(os.getpid()),
        launch_at=time.time(),
    )
    atomic_state(state)
    process = subprocess.Popen(
        [
            sys.executable,
            "-B",
            str(Path(config.PROJECT_ROOT) / "mcp" / "upload_worker.py"),
            state["task_id"],
            str(lock_fd),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        pass_fds=(lock_fd,),
    )
    # Wait only for local PID handoff, never for remote checks or transfer.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with open(task_path(state["task_id"]), encoding="utf-8") as stream:
            current = json.load(stream)
        if current.get("pid") == process.pid:
            return report(current)
        if process.poll() is not None:
            raise FileToolError("本地上传进程启动失败；任务状态保留")
        time.sleep(0.02)
    return report(state)


def upload_file(args, *, login=None, launch_worker=None, resolve_roots=None, resolve_path=None):
    login = transport.ensure_login if login is None else login
    launch_worker = start_worker if launch_worker is None else launch_worker
    resolve_roots = roots_config if resolve_roots is None else resolve_roots
    resolve_path = request_path if resolve_path is None else resolve_path
    create_parents = args.get("create_parents", False)
    executable = args.get("executable", False)
    if type(create_parents) is not bool or type(executable) is not bool:
        raise FileToolError("create_parents 和 executable 必须是布尔值")
    local_path, identity = safe_local_source(args.get("local_path"))
    context = config.resolve_context(args.get("server"))
    server = context["SERVER"]
    roots = resolve_roots(context=context)
    remote = resolve_path(args.get("remote_path"), roots)
    name = os.path.basename(remote)
    if not name or name in (".", "..") or any(remote == r.rstrip("/") for r in roots):
        raise FileToolError("远端目标路径不能是根目录")
    login(server)
    task_id = uuid.uuid4().hex
    fd = active_lock(task_id)
    if fd is None:
        return busy_report(task_id)
    try:
        now = time.time()
        state = dict(
            task_id=task_id,
            server=server,
            local_path=str(local_path),
            remote_path=remote,
            roots=roots,
            create_parents=create_parents,
            executable=executable,
            part_name=f".remote-ws-upload-{task_id}.part",
            resume=False,
            identity=identity,
            state="starting",
            phase="starting",
            uploaded_bytes=0,
            verified_bytes=0,
            total_size=identity["size"],
            created_at=now,
            updated_at=now,
        )
        return launch_worker(state, fd)
    finally:
        os.close(fd)


def upload_query(args):
    if not isinstance(args, dict) or "action" not in args:
        raise FileToolError("action 必填，且必须是 list 或 status")
    action = args["action"]
    if not isinstance(action, str):
        raise FileToolError("action 必须是 list 或 status")
    types = dict(state=str, offset=int, limit=int, task_id=str, wait_sec=int, verbose=bool)
    for key, value in args.items():
        if key in types and type(value) is not types[key]:
            raise FileToolError(f"{key} 类型无效")
    if action == "list":
        allowed = {"action", "state", "offset", "limit", "verbose"}
        if set(args) - allowed:
            raise FileToolError("action=list 仅接受 state/offset/limit/verbose")
        return list_uploads({key: value for key, value in args.items() if key != "action"})
    if action == "status":
        allowed = {"action", "task_id", "wait_sec", "verbose"}
        if set(args) - allowed:
            raise FileToolError("action=status 仅接受 task_id/wait_sec/verbose")
        if "task_id" not in args:
            raise FileToolError("action=status 时 task_id 必填")
        return upload_status({key: value for key, value in args.items() if key != "action"})
    raise FileToolError("action 必须是 list 或 status")


def upload_status(args):
    verbose = verbosity(args)
    wait = integer(args, "wait_sec", 0, 0, 10)
    deadline = time.monotonic() + wait
    while True:
        state = load_state(args.get("task_id"))
        if state["state"] not in ACTIVE or time.monotonic() >= deadline:
            return report(state, verbose)
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))


def list_uploads(args):
    verbose = verbosity(args)
    limit = integer(args, "limit", 5, 1, 100)
    offset = integer(args, "offset", 0, 0, 2**63 - 1)
    wanted = args.get("state")
    if wanted is not None and wanted not in STATES:
        raise FileToolError("无效上传状态")
    records, unreadable = [], []
    for path in jobs_dir().glob("*.json"):
        if not re.fullmatch(r"[a-f0-9]{32}", path.stem):
            continue
        try:
            state = load_state(path.stem)
            if wanted is None or state["state"] == wanted:
                records.append(state)
        except (OSError, ValueError, KeyError, TypeError, FileToolError):
            unreadable.append(path.stem)
    records.sort(key=lambda s: (s.get("created_at", 0), s["task_id"]), reverse=True)
    rows = []
    for state in records[offset : offset + limit]:
        row = report_state(state, verbose)
        keys = ROW_KEYS + (("created_at", "updated_at") if verbose else ())
        projected = {k: row[k] for k in keys if k in row}
        if state["state"] in ("interrupted", "cancelled") and row.get("message"):
            projected["message"] = row["message"]
        rows.append(projected)
        if len(json.dumps(rows, ensure_ascii=False)) > MAX_TEXT - 2000:
            rows.pop()
            break
    next_offset = offset + len(rows)
    return json.dumps(
        dict(
            tasks=rows,
            total=len(records),
            next_offset=next_offset if next_offset < len(records) else None,
            unreadable_task_ids=unreadable[:100],
        ),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def upload_control(args, *, login=None, launch_worker=None, resolve_roots=None, resolve_path=None):
    if not isinstance(args, dict):
        raise FileToolError("上传控制参数必须是对象")
    action = args.get("action")
    if not isinstance(action, str) or action not in ("start", "cancel", "resume"):
        raise FileToolError("action 必填，且必须是 start/cancel/resume")
    if action == "start":
        allowed = {"action", "local_path", "remote_path", "server", "create_parents", "executable"}
        required = ("local_path", "remote_path")
        str_keys = ("action", "local_path", "remote_path", "server")
        bool_keys = ("create_parents", "executable")
    else:
        allowed = {"action", "task_id"}
        required = ("task_id",)
        str_keys = ("action", "task_id")
        bool_keys = ()
    if set(args) - allowed:
        raise FileToolError(f"action={action} 不接受其他分支或未知参数")
    for key in required:
        if key not in args:
            raise FileToolError(f"action={action} 时 {key} 必填")
    for key, value in args.items():
        if key in str_keys:
            if not isinstance(value, str) or not value or "\x00" in value:
                raise FileToolError(f"{key} 必须是非空有效字符串")
        elif key in bool_keys:
            if type(value) is not bool:
                raise FileToolError(f"{key} 必须是布尔值")
    if action == "start":
        return upload_file(
            {key: value for key, value in args.items() if key != "action"},
            login=login,
            launch_worker=launch_worker,
            resolve_roots=resolve_roots,
            resolve_path=resolve_path,
        )
    login = transport.ensure_login if login is None else login
    launch_worker = start_worker if launch_worker is None else launch_worker
    task_id = args["task_id"]
    state = load_state(task_id)
    if action == "cancel":
        if state["state"] in ACTIVE and alive(state):
            # Signal the worker itself via pidfd; never signal master SSH or a numeric PID.
            if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
                raise FileToolError("本地 WSL 不支持安全 pidfd 取消，未向数字 PID 发送信号")
            try:
                pidfd = os.pidfd_open(state["pid"])
            except ProcessLookupError:
                return report(load_state(task_id))
            try:
                if alive(state):
                    signal.pidfd_send_signal(pidfd, signal.SIGTERM)
            except ProcessLookupError:
                pass
            finally:
                os.close(pidfd)
            return upload_status(dict(task_id=task_id, wait_sec=2))
        return report(state)
    if state["state"] == "completed":
        raise FileToolError("任务已经完成")
    fd = active_lock(task_id)
    if fd is None:
        return busy_report(task_id)
    try:
        state = load_state(task_id)
        if state["state"] in ACTIVE:
            raise FileToolError("任务仍在运行")
        local_path, current_identity = safe_local_source(state["local_path"])
        if str(local_path) != state["local_path"] or current_identity != state["identity"]:
            raise FileToolError("本地源文件已变化，拒绝续传")
        login(state["server"])
        state.update(
            resume=True,
            state="starting",
            phase="verifying_remote",
            verified_bytes=0,
            pid=None,
            pid_token=None,
            message="后台核对远端部分文件后手动续传",
            speed_bytes_sec=None,
            eta_sec=None,
            updated_at=time.time(),
        )
        return launch_worker(state, fd)
    finally:
        os.close(fd)
