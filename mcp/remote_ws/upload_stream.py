"""Detached local upload streaming and checkpoint loop."""
import hashlib
import json
import os
import select
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from . import transport
from .sources.upload import REMOTE_SOURCE
from .upload_state import atomic_state, file_identity, load_state, pid_identity, safe_local_source
from .validation import FileToolError


CHUNK_SIZE = 256 * 1024


class Cancelled(Exception):
    pass


def worker(task_id, lock_fd, *, command=None):
    """Runs solely in the detached local WSL process, never on the server."""
    if command is None:
        command = lambda server: transport.ssh_command(server, REMOTE_SOURCE)
    state = load_state(task_id)
    state.update(
        pid=os.getpid(),
        pid_token=pid_identity(os.getpid()),
        state="running",
        phase="verifying_remote",
        verified_bytes=0,
        speed_bytes_sec=None,
        eta_sec=None,
        updated_at=time.time(),
    )
    child = None
    local_fd = None
    h = hashlib.sha256()
    last = time.monotonic()
    cancel_requested = False
    trailer_sent = False

    def snapshot():
        state["updated_at"] = time.time()
        atomic_state(state)

    def cancel(signum, frame):
        # Flag keeps a signal from splitting read/hash/write/byte-count updates.
        nonlocal cancel_requested
        cancel_requested = True

    def check_cancel():
        if cancel_requested:
            raise Cancelled()

    def stream_read(length):
        while True:
            check_cancel()
            ready, _, _ = select.select([child.stdout], [], [], 0.2)
            if ready:
                return os.read(child.stdout.fileno(), length)

    def try_read_remote_error():
        if child is None or child.stdout is None:
            return None
        try:
            ready, _, _ = select.select([child.stdout], [], [], 0.5)
            if not ready:
                return None
            data = bytearray()
            while len(data) < 65536:
                ready, _, _ = select.select([child.stdout], [], [], 0.2)
                if not ready:
                    break
                ch = os.read(child.stdout.fileno(), 1)
                if not ch:
                    break
                data.extend(ch)
                if ch == b"\n":
                    value = json.loads(data.decode("utf-8"))
                    if isinstance(value, dict) and not value.get("ok") and value.get("error"):
                        return value["error"]
                    return None
        except (OSError, ValueError, UnicodeDecodeError):
            return None
        return None

    def stream_write(data):
        view = memoryview(data)
        pos = 0
        while pos < len(view):
            check_cancel()
            _, writable, _ = select.select([], [child.stdin], [], 0.2)
            if not writable:
                continue
            try:
                written = os.write(child.stdin.fileno(), view[pos:])
            except BlockingIOError:
                continue
            except BrokenPipeError as error:
                remote_error = try_read_remote_error()
                raise FileToolError(
                    remote_error or "SSH 上传通道中断，远端部分文件已保留；可手动续传"
                ) from error
            if written <= 0:
                raise FileToolError("SSH 上传通道中断，远端部分文件已保留；可手动续传")
            pos += written

    def close_child_stdin():
        if child is not None and child.stdin is not None and not child.stdin.closed:
            try:
                child.stdin.close()
            except OSError:
                pass

    def read_json_line(error_message="上传字节流中断；可用 connection_query(action=\"diagnose\") 检查后手动续传"):
        data = bytearray()
        while len(data) < 65536:
            ch = stream_read(1)
            if not ch:
                raise FileToolError(error_message)
            data.extend(ch)
            if ch == b"\n":
                try:
                    value = json.loads(data.decode("utf-8"))
                except (ValueError, UnicodeDecodeError) as error:
                    raise FileToolError("远端上传协议响应无效") from error
                if not isinstance(value, dict):
                    raise FileToolError("远端上传协议响应无效")
                if not value.get("ok"):
                    message = value.get("error", "远端上传失败")
                    if value.get("uncertain"):
                        message += '；远端目标可能已发布，请用 file_query(action="list") 确认，勿盲目重传'
                    raise FileToolError(message)
                return value
        raise FileToolError("远端上传协议行过长")

    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGINT, cancel)
    atomic_state(state)
    try:
        resolved_path, path_identity = safe_local_source(state["local_path"])
        if resolved_path != Path(state["local_path"]) or path_identity != state["identity"]:
            raise FileToolError("本地源文件已变化，拒绝上传")
        local_fd = os.open(resolved_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        before_st = os.fstat(local_fd)
        if not stat.S_ISREG(before_st.st_mode):
            raise FileToolError("本地源文件必须是普通文件")
        if file_identity(before_st) != state["identity"]:
            raise FileToolError("本地源文件已变化，拒绝上传")

        total_size = state["identity"]["size"]
        state["total_size"] = total_size
        state.update(phase="verifying_remote", message="连接远端并校验目标及已上传部分")
        snapshot()

        # Capture stderr to a local temporary file to avoid pipe backpressure.
        with tempfile.TemporaryFile() as errors:
            child = subprocess.Popen(
                command(state["server"]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=errors,
                bufsize=0,
            )
            os.set_blocking(child.stdin.fileno(), False)
            header = dict(
                operation="upload",
                protocol=1,
                path=state["remote_path"],
                roots=state["roots"],
                create_parents=bool(state.get("create_parents", False)),
                executable=bool(state.get("executable", False)),
                part_name=state["part_name"],
                total_size=total_size,
                resume=bool(state.get("resume", False)),
            )
            stream_write(json.dumps(header, ensure_ascii=False).encode("utf-8") + b"\n")
            head = read_json_line()
            offset = head.get("offset")
            remaining = head.get("remaining")
            prefix_sha256 = head.get("prefix_sha256")
            if (
                head.get("protocol") != 1
                or head.get("ready") is not True
                or type(offset) is not int
                or not 0 <= offset <= total_size
                or type(remaining) is not int
                or remaining != total_size - offset
                or not isinstance(prefix_sha256, str)
                or len(prefix_sha256) != 64
            ):
                raise FileToolError("上传协议或远端偏移无效")
            if head.get("path"):
                state["remote_path"] = head["path"]

            state.update(phase="verifying_local", verified_bytes=0, message="核对本地源文件与远端已上传部分")
            snapshot()
            left_prefix = offset
            while left_prefix:
                check_cancel()
                chunk = os.read(local_fd, min(CHUNK_SIZE, left_prefix))
                if not chunk:
                    if remaining == 0:
                        try:
                            stream_write(json.dumps({"abort": True}).encode("utf-8") + b"\n")
                        except (OSError, FileToolError, Cancelled):
                            pass
                    close_child_stdin()
                    raise FileToolError("本地源文件截短，拒绝续传")
                h.update(chunk)
                left_prefix -= len(chunk)
                state["verified_bytes"] = offset - left_prefix
                if time.monotonic() - last >= 0.5:
                    snapshot()
                    last = time.monotonic()
            if h.hexdigest() != prefix_sha256:
                # Only send JSON abort when remaining == 0; when remaining > 0,
                # remote is reading raw bytes and closing stdin preserves .part cleanly.
                if remaining == 0:
                    try:
                        stream_write(json.dumps({"abort": True}).encode("utf-8") + b"\n")
                    except (OSError, FileToolError, Cancelled):
                        pass
                close_child_stdin()
                raise FileToolError("本地文件与远端已上传部分不一致，拒绝续传")

            os.lseek(local_fd, offset, os.SEEK_SET)
            state.update(
                uploaded_bytes=offset,
                verified_bytes=offset,
                phase="transferring",
                message="传输中",
            )
            rate_start = time.monotonic()
            rate_base = offset
            last = rate_start
            snapshot()

            left = remaining
            while left:
                check_cancel()
                chunk = os.read(local_fd, min(CHUNK_SIZE, left))
                if not chunk:
                    close_child_stdin()
                    raise FileToolError("本地源文件在传输期间被截短，不发布最终文件")
                stream_write(chunk)
                h.update(chunk)
                state["uploaded_bytes"] += len(chunk)
                left -= len(chunk)
                now = time.monotonic()
                if now - last >= 0.5:
                    rate = (state["uploaded_bytes"] - rate_base) / max(now - rate_start, 0.001)
                    prior = state.get("speed_bytes_sec")
                    rate = rate if prior is None else prior * 0.6 + rate * 0.4
                    state.update(
                        speed_bytes_sec=round(rate, 1),
                        eta_sec=round(left / rate, 1) if rate > 0 else None,
                    )
                    snapshot()
                    last, rate_start, rate_base = now, now, state["uploaded_bytes"]

            after_fd = file_identity(os.fstat(local_fd))
            try:
                after_path = file_identity(os.stat(state["local_path"], follow_symlinks=False))
            except OSError:
                after_path = None
            stable = after_fd == state["identity"] and after_path == state["identity"]
            digest = h.hexdigest()
            stream_write(json.dumps({"sha256": digest, "stable": stable}).encode("utf-8") + b"\n")
            trailer_sent = True
            close_child_stdin()

            state.update(
                phase="verifying_final",
                message="核对远端完整 SHA-256 并原子发布",
                speed_bytes_sec=None,
                eta_sec=None,
            )
            snapshot()
            final = read_json_line(
                '远端发布响应中断；目标可能已发布，请用 file_query(action="list") 确认，勿盲目重传'
            )
            if not stable:
                raise FileToolError("本地源文件在传输期间发生变化，不发布最终文件")
            if (
                final.get("protocol") != 1
                or final.get("published") is not True
                or final.get("sha256") != digest
                or final.get("size") != total_size
            ):
                raise FileToolError("远端发布核验失败，未确认上传完成")
            try:
                rc = child.wait(timeout=15)
            except subprocess.TimeoutExpired as error:
                raise FileToolError(
                    '远端已报告发布成功，但 SSH 进程未及时退出；请用 file_query(action="list") 确认远端文件状态'
                ) from error
            if rc != 0:
                raise FileToolError(
                    '远端已报告发布成功，但 SSH 上传进程异常退出；请用 file_query(action="list") 确认远端文件状态'
                )
            state.update(
                state="completed",
                phase="completed",
                sha256=digest,
                verified_bytes=total_size,
                message="校验通过，上传完成",
                speed_bytes_sec=None,
                eta_sec=None,
            )
    except Cancelled:
        if trailer_sent:
            state.update(
                state="interrupted",
                message="取消时已进入远端最终发布阶段，请用 file_query(action=\"list\") 确认目标状态",
            )
        else:
            state.update(
                state="cancelled",
                message="用户取消，远端部分文件已保留；可手动续传",
            )
    except Exception as error:
        state.update(state="interrupted", message=str(error))
    finally:
        # Ignore additional cancellation while committing the last checkpoint.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        close_child_stdin()
        if child:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            if child.stdout is not None and not child.stdout.closed:
                try:
                    child.stdout.close()
                except OSError:
                    pass
        if local_fd is not None:
            try:
                os.close(local_fd)
            except OSError:
                pass
        snapshot()
        os.close(lock_fd)
