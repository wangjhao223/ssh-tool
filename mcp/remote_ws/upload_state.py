"""Task-scoped upload records, locks, process identity and local source checks."""
import fcntl
import json
import os
import re
import stat
import subprocess
import time
import uuid
from pathlib import Path

from . import config
from .download_state import ACTIVE, TASK_RE, alive, integer, pid_identity, task_name, verbosity
from .validation import FileToolError


PART_RE = re.compile(r"^\.remote-ws-upload-[a-f0-9]{32}\.part$")
STATES = ACTIVE | {"completed", "cancelled", "interrupted"}
SUMMARY_KEYS = (
    "task_id", "server", "local_path", "remote_path", "state", "phase",
    "uploaded_bytes", "total_size", "percent", "speed_bytes_sec", "eta_sec",
    "sha256", "message", "create_parents", "executable",
)
VERBOSE_KEYS = SUMMARY_KEYS + ("created_at", "updated_at", "verified_bytes", "part_name", "roots")
ROW_KEYS = (
    "task_id", "server", "local_path", "remote_path", "state",
    "uploaded_bytes", "total_size", "percent",
)


def _under(path, root):
    norm_root = root.rstrip("/")
    return path == norm_root or path.startswith(norm_root + "/")


def file_identity(st):
    return {
        "device": st.st_dev,
        "inode": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "ctime_ns": st.st_ctime_ns,
    }


def _denied_roots():
    ssh_dir = os.path.realpath(os.path.expanduser("~/.ssh"))
    config_dir = os.path.realpath(config.CONFIG_DIR)
    return (
        (ssh_dir, "禁止上传 SSH 密钥或配置目录中的文件"),
        (config_dir, "禁止上传 remote-ws 配置目录中的文件"),
        ("/proc", "禁止上传 /proc 伪文件系统中的文件"),
        ("/sys", "禁止上传 /sys 伪文件系统中的文件"),
        ("/dev", "禁止上传 /dev 设备文件"),
    )


def _denied_files():
    return ("/etc/shadow", "/etc/gshadow")


def _check_local_denylist(path, label=None):
    for root, reason in _denied_roots():
        if _under(path, root):
            raise FileToolError(reason)
    if path in _denied_files():
        raise FileToolError(f"禁止上传敏感系统文件: {label or path}")


def safe_local_source(local_path):
    """Validate and resolve a regular local file outside credential/pseudo-FS paths."""
    if not isinstance(local_path, str) or not local_path or "\x00" in local_path:
        raise FileToolError("本地文件路径无效")
    raw = local_path
    if re.match(r"^[A-Za-z]:[\\/]", raw):
        try:
            raw = subprocess.run(
                ["wslpath", "-u", raw], capture_output=True, text=True, check=True, timeout=10
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError) as error:
            raise FileToolError(f"无法转换 Windows 本地路径: {local_path}") from error
        if not raw or "\x00" in raw:
            raise FileToolError("本地文件路径无效")
    else:
        raw = os.path.expanduser(raw)
    lexical = os.path.abspath(raw)
    # Check lexical path before realpath so /proc, /sys, /dev are never probed.
    for root, reason in _denied_roots():
        if root in ("/proc", "/sys", "/dev") and _under(lexical, root):
            raise FileToolError(reason)
    try:
        real_path = os.path.realpath(raw, strict=True)
    except OSError as error:
        raise FileToolError(f"本地源文件不存在或不可访问: {local_path}") from error
    _check_local_denylist(real_path, label=real_path)
    try:
        st = os.lstat(real_path)
    except OSError as error:
        raise FileToolError(f"无法读取本地源文件元数据: {local_path}") from error
    if not stat.S_ISREG(st.st_mode):
        raise FileToolError("本地源文件必须是普通文件，不接受目录、FIFO、设备或套接字")
    return Path(real_path), file_identity(st)


def uploads_dir():
    task = task_name()
    config.ensure_user_dir(config.STATE_DIR)
    base = config.ensure_user_dir(os.path.join(config.STATE_DIR, "uploads"))
    return Path(config.ensure_user_dir(os.path.join(base, task)))


def jobs_dir():
    return Path(config.ensure_user_dir(os.path.join(str(uploads_dir()), ".jobs")))


def _safe_job_path(path):
    base = jobs_dir()
    if path.parent != base:
        raise FileToolError("上传任务记录路径无效")
    if path.is_symlink():
        raise FileToolError("上传任务记录不可使用符号链接")
    return path


def task_path(task_id):
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise FileToolError("无效任务 ID")
    return _safe_job_path(jobs_dir() / (task_id + ".json"))


def atomic_state(state, *, sync=None, replace=None):
    sync = os.fsync if sync is None else sync
    replace = os.replace if replace is None else replace
    path = task_path(state["task_id"])
    temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        with open(temp, "x", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            sync(stream.fileno())
        replace(temp, path)
    finally:
        if temp.exists():
            temp.unlink()


def load_state(task_id):
    try:
        path = task_path(task_id)
        with open(path, encoding="utf-8") as stream:
            state = json.load(stream)
    except FileNotFoundError as error:
        raise FileToolError("找不到上传任务") from error
    except (ValueError, UnicodeDecodeError) as error:
        raise FileToolError("上传记录结构损坏") from error
    if (
        not isinstance(state, dict)
        or state.get("task_id") != task_id
        or state.get("state") not in STATES
        or type(state.get("uploaded_bytes")) is not int
        or state["uploaded_bytes"] < 0
        or not isinstance(state.get("created_at", 0), (int, float))
        or not isinstance(state.get("identity"), dict)
        or not isinstance(state.get("part_name"), str)
        or not PART_RE.fullmatch(state["part_name"])
    ):
        raise FileToolError("上传记录结构损坏")
    launching = (
        state["state"] == "starting"
        and not state.get("pid")
        and state.get("launcher_token")
        and pid_identity(state.get("launcher_pid")) == state["launcher_token"]
        and time.time() - state.get("launch_at", 0) < 10
    )
    if state["state"] in ACTIVE and not alive(state) and not launching:
        # Do not persist from a reader: a newly started worker could be writing.
        state["state"] = "interrupted"
        state["message"] = "本地后台进程已退出；远端部分文件已保留，可手动续传"
    return state


def report_state(state, verbose=False):
    size = state.get("total_size")
    count = state.get("uploaded_bytes", 0)
    result = dict(state)
    if size:
        result["percent"] = min(100.0, round(count * 100 / size, 2))
    elif size == 0:
        result["percent"] = 100.0 if state["state"] == "completed" else 0.0
    else:
        result["percent"] = None
    if state["state"] not in ACTIVE or state.get("phase") != "transferring":
        result["speed_bytes_sec"] = None
        result["eta_sec"] = None
    elif time.time() - state.get("updated_at", 0) > 2:
        result["speed_bytes_sec"] = 0
        result["eta_sec"] = None
    keys = VERBOSE_KEYS if verbose else SUMMARY_KEYS
    projected = {key: result[key] for key in keys if key in result and result[key] is not None}
    if state["state"] == projected.get("phase"):
        projected.pop("phase", None)
    return projected


def report(state, verbose=False):
    return json.dumps(report_state(state, verbose), ensure_ascii=False, separators=(",", ":"))


def busy_report(task_id):
    return json.dumps(
        dict(state="busy", task_id=task_id, message="该上传任务忙碌，不建立队列"),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def active_lock(task_id):
    path = _safe_job_path(task_path(task_id).with_suffix(".lock"))
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


__all__ = [
    "ACTIVE",
    "PART_RE",
    "ROW_KEYS",
    "STATES",
    "SUMMARY_KEYS",
    "TASK_RE",
    "VERBOSE_KEYS",
    "active_lock",
    "alive",
    "atomic_state",
    "busy_report",
    "file_identity",
    "integer",
    "jobs_dir",
    "load_state",
    "pid_identity",
    "report",
    "report_state",
    "safe_local_source",
    "task_name",
    "task_path",
    "uploads_dir",
    "verbosity",
]
