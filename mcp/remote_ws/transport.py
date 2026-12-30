"""Bounded shell SSH execution and in-memory Python JSON transport."""
import codecs
import json
import os
import selectors
import shlex
import subprocess
import sys
import time

import local_connection as connection
from remote_ws.validation import FileToolError, ToolError

MAX_OUTPUT = 30000
HOST_PREFIX = "srv-"
CONNECT_SCRIPT = os.path.join(connection.PROJECT_ROOT, "scripts", "connect.sh")


def connect_cmd(name):
    return f"bash {shlex.quote(CONNECT_SCRIPT)} {shlex.quote(name)}"


def not_connected_hint(name):
    return (f"未连接 {HOST_PREFIX}{name}。请在 WSL 运行 {connect_cmd(name)} 登录；"
            f"密码仅在登录终端输入。")


def truncate(text, limit=MAX_OUTPUT):
    if len(text) <= limit:
        return text
    marker = f"\n…[截断 {len(text) - limit} 字符，可重定向到文件分段读]…\n"
    available = max(0, limit - len(marker))
    head = available // 3
    tail = available - head
    return text[:head] + marker + (text[-tail:] if tail else "")


class LimitedText:
    """Bounded Unicode head/tail while continuing to drain both pipes."""
    def __init__(self, limit):
        self.limit, self.count, self.head, self.tail = limit, 0, '', ''
        self.decoder = codecs.getincrementaldecoder('utf-8')('replace')

    def feed(self, data, final=False):
        text = self.decoder.decode(data, final=final)
        self.count += len(text)
        head = self.limit // 3
        self.head += text[:max(0, head-len(self.head))]
        self.tail = (self.tail + text)[-(self.limit-head):]

    def render(self, limit):
        if not self.count:
            return ''
        if self.count <= limit:
            remaining = self.count-len(self.head)
            return self.head + (self.tail[-remaining:] if remaining else '')
        marker = f'\n[省略约 {self.count-limit} 字符]\n'
        available = max(0, limit-len(marker))
        head = available // 3
        tail = available-head
        return self.head[:head] + marker + (self.tail[-tail:] if tail else '')


def bounded_run(cmd, timeout, limit):
    streams = [LimitedText(limit), LimitedText(limit)]
    start = time.monotonic()
    child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, bufsize=0)
    def output():
        out, err = streams
        return (out.render(limit-min(err.count, limit//2)),
                err.render(limit-min(out.count, limit//2)))
    try:
        with selectors.DefaultSelector() as selector:
            for stream, buffer in zip((child.stdout, child.stderr), streams):
                selector.register(stream, selectors.EVENT_READ, buffer)
            while selector.get_map():
                remaining = timeout-(time.monotonic()-start)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                for key, _ in selector.select(min(.2, remaining)):
                    data = os.read(key.fd, 65536)
                    key.data.feed(data, final=not data)
                    if not data:
                        selector.unregister(key.fileobj)
            rc = child.wait(timeout=max(.001, timeout-(time.monotonic()-start)))
        return rc, *output()
    except subprocess.TimeoutExpired:
        out, err = output()
        raise subprocess.TimeoutExpired(cmd, timeout, output=out.encode(), stderr=err.encode())
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        child.stdout.close()
        child.stderr.close()


def ssh_run(name, script, timeout, max_output_chars=None):
    host = HOST_PREFIX + name
    if not connection.is_connected(host) and os.environ.get("REMOTE_WS_LOGIN_GUI") == "1":
        try:
            connection.ensure_connected(name)
        except connection.LoginError as error:
            raise ToolError(str(error)) from error
    cmd = connection.ssh_args() + ["-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, "bash -c " + shlex.quote(script)]
    start = time.time()
    try:
        if max_output_chars is None:
            result = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
            rc, out, err = result.returncode, result.stdout.decode('utf-8', 'replace'), result.stderr.decode('utf-8', 'replace')
        else:
            rc, out, err = bounded_run(cmd, timeout, max_output_chars)
    except subprocess.TimeoutExpired as error:
        out = (error.stdout or b"").decode("utf-8", "replace") + (error.stderr or b"").decode("utf-8", "replace")
        raise ToolError(
            f"超过 {timeout}s 未结束，状态不确定：先用 job_query(action=list/tail) 查任务/日志，勿重跑；长任务用 job_control(action=start)。"
            f"已收到的输出:\n{truncate(out)}")
    if rc == 255:
        connection.invalidate_connection_cache(host)
        pool = sys.modules.get("remote_ws.worker_pool")
        if pool is not None:
            try:
                pool.discard_server(name)
            except Exception:  # noqa: BLE001
                pass
        shell_mod = sys.modules.get("remote_ws.shell_sessions")
        if shell_mod is not None:
            try:
                shell_mod.discard_server(name)
            except Exception:  # noqa: BLE001
                pass
        classified = connection.classify_ssh_error(err)
        if classified:
            code, summary = classified
            extra = (not_connected_hint(name) if code == "authentication_failed" else
                     f"请调用 connection_query(action=\"diagnose\", server=\"{name}\") 检查。")
            raise ToolError(f"[{code}] {summary}\n{extra}\n"
                            + fmt_result(rc, out, err, time.time() - start))
    return rc, out, err, time.time() - start


def fold_carriage_returns(text):
    """Collapse progress-bar overwrites separated by bare CR while preserving CRLF."""
    if "\r" not in text:
        return text
    lines = text.split("\n")
    folded = []
    last = len(lines) - 1
    for idx, line in enumerate(lines):
        cr_eol = idx < last and line.endswith("\r")
        body = line[:-1] if cr_eol else line
        if "\r" in body:
            parts = [part for part in body.split("\r") if part]
            body = parts[-1] if parts else ""
        folded.append(body + ("\r" if cr_eol else ""))
    return "\n".join(folded)


def fmt_result(rc, out, err, elapsed, extra=""):
    out = fold_carriage_returns(out).rstrip("\n")
    err = fold_carriage_returns(err).rstrip("\n")
    limits = (MAX_OUTPUT, MAX_OUTPUT)
    if len(out) + len(err) > MAX_OUTPUT:
        limits = (MAX_OUTPUT - min(len(err), MAX_OUTPUT // 2),
                  MAX_OUTPUT - min(len(out), MAX_OUTPUT // 2))
    parts = [f"exit_code: {rc}" + (f"   耗时: {elapsed:.1f}s" if elapsed >= 5 else "") + extra]
    if out:
        body = truncate(out, limits[0])
        parts.append("--- stdout ---\n" + body if err else body)
    if err:
        parts.append("--- stderr ---\n" + truncate(err, limits[1]))
    if not out and not err:
        parts.append("(无输出)")
    return "\n".join(parts)


def ensure_login(server):
    if not connection.is_connected("srv-" + server):
        if os.environ.get("REMOTE_WS_LOGIN_GUI") == "1":
            connection.ensure_connected(server)
        else:
            raise FileToolError(f"尚未连接，请在 WSL 运行 {connect_cmd(server)} 登录；本次远程操作尚未执行")


def ssh_command(server, source):
    return connection.ssh_args() + ["-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                                    "srv-" + server, "python3 -S -B -c " + shlex.quote(source)]


def _worker_idle_sec():
    raw = os.environ.get("REMOTE_WS_WORKER_IDLE_SEC", "").strip()
    if not raw:
        return 120.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if not (value > 0.0) or value == float("inf"):
        return 0.0
    return min(value, 3600.0)


def _invalidate_on_disconnect(server, rc, classified):
    if rc == 255 or classified is not None:
        connection.invalidate_connection_cache("srv-" + server)
        pool = sys.modules.get("remote_ws.worker_pool")
        if pool is not None:
            try:
                pool.discard_server(server)
            except Exception:  # noqa: BLE001
                pass
        shell_mod = sys.modules.get("remote_ws.shell_sessions")
        if shell_mod is not None:
            try:
                shell_mod.discard_server(server)
            except Exception:  # noqa: BLE001
                pass


def remote_json(server, payload, timeout=120, *, source):
    ensure_login(server)
    idle_sec = _worker_idle_sec()
    try:
        if idle_sec > 0.0:
            from remote_ws import worker_pool
            rc, stdout, stderr = worker_pool.execute(
                server, payload, timeout=timeout, source=source, idle_sec=idle_sec)
        else:
            command = ssh_command(server, source)
            result = subprocess.run(command, input=json.dumps(payload).encode(),
                                    capture_output=True, timeout=timeout)
            rc, stdout, stderr = result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired as error:
        message = {'edit': '编辑执行状态不确定，请用 file_query(action=read) 重新读取确认结果，不得自动重写',
                   'create': '新建文件状态不确定，请用 file_query(action=read) 或 list 确认，不得自动重写',
                   'stop': '停止执行状态不确定，请先用 job_query(action=list) 确认，不得自动重复停止'}.get(
                       payload['operation'], '读取超时，请先用 connection_query(action=diagnose) 诊断连接')
        raise FileToolError(message) from error
    try:
        value = json.loads(stdout)
        if not isinstance(value, dict):
            raise ValueError('expected JSON object')
    except (ValueError, UnicodeDecodeError) as error:
        extra = {'edit': '；编辑状态不确定，请用 file_query(action=read) 重新读取，不自动重写',
                 'create': '；新建文件状态不确定，请用 file_query(action=read) 或 list 确认，不自动重写',
                 'stop': '；停止状态不确定，请先用 job_query(action=list) 查询，不自动重复停止'}.get(payload['operation'], '')
        classified = connection.classify_ssh_error(stderr.decode('utf-8', 'replace'))
        _invalidate_on_disconnect(server, rc, classified)
        raise FileToolError((f"[{classified[0]}] {classified[1]}" if classified
                             else "远端 Python 不可用或响应中断，请用 connection_query(action=diagnose) 检查") + extra) from error
    if not value.get('ok'):
        message = value.get('error', '远程操作失败')
        if value.get('uncertain'):
            message += ('；停止可能已部分执行，请用 job_query(action=list) 确认，不自动重复停止'
                        if payload['operation'] == 'stop' else
                        '；文件可能已写入，请用 file_query(action=read) 重新读取确认，不自动重写')
        raise FileToolError(message)
    value.pop('ok', None)
    return value
