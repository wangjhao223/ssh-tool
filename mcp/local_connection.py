#!/usr/bin/env python3
"""Tool-scoped shared SSH connection, diagnosis, login and local CLI."""
import fcntl
import hashlib
import os
import pwd
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time

from remote_ws.config import (
    CONFIG_DIR, CONFIG_KEYS, CONF_FILE, DOWNLOAD_ROOT, KNOWN_HOSTS,
    PATH_CONFIG_KEYS, PROJECT_ROOT, SERVER_RE, SSH_CONFIG, STATE_DIR,
    check_config_dir, configured_project, configured_servers, ensure_user_dir,
    read_config, resolve_server, server_arg_desc, user_path,
)
from remote_ws.validation import LoginError


def runtime_dir():
    scope = os.environ.get("REMOTE_WS_SOCKET_SCOPE", "tool").strip().lower()
    if scope == "config":
        seed = CONFIG_DIR
    elif scope in ("", "tool"):
        seed = PROJECT_ROOT
    else:
        raise LoginError("REMOTE_WS_SOCKET_SCOPE 只能是 tool 或 config")
    identity = hashlib.sha256(os.fsencode(seed)).hexdigest()[:16]
    path = f"/tmp/remote-ws-{os.getuid()}-{identity}"
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise LoginError(f"Unsafe local SSH state directory: {path}")
    os.chmod(path, 0o700)
    return path


def ssh_args():
    return ["ssh", "-F", SSH_CONFIG,
            "-o", f"ControlPath={runtime_dir()}/cm-%C",
            "-o", f"UserKnownHostsFile={KNOWN_HOSTS}"]


_CONNECTED_CACHE = {}
_CONNECTED_CACHE_LOCK = threading.Lock()
_DEFAULT_CONN_CACHE_SEC = 3.0
_MAX_CONN_CACHE_SEC = 60.0


def _conn_cache_ttl():
    raw = os.environ.get("REMOTE_WS_CONN_CACHE_SEC", "").strip()
    if not raw:
        return _DEFAULT_CONN_CACHE_SEC
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if not (value > 0.0) or value == float("inf"):
        return 0.0
    return min(value, _MAX_CONN_CACHE_SEC)


def _conn_cache_key(host):
    scope = os.environ.get("REMOTE_WS_SOCKET_SCOPE", "tool").strip().lower()
    return (SSH_CONFIG, scope, host)


def invalidate_connection_cache(host=None):
    """Clear positive connection cache for one host or all hosts."""
    with _CONNECTED_CACHE_LOCK:
        if host is None:
            _CONNECTED_CACHE.clear()
            return
        targets = {host}
        if not host.startswith("srv-"):
            targets.add("srv-" + host)
        for key in [k for k in _CONNECTED_CACHE if k[2] in targets]:
            del _CONNECTED_CACHE[key]


def _discard_pooled_workers(host_or_server):
    """Best-effort eviction of idle workers and PTY sessions for a server without eager imports."""
    server = host_or_server[4:] if host_or_server.startswith("srv-") else host_or_server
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


def is_connected(host):
    """Local control-socket check with short-TTL positive-only caching."""
    ttl = _conn_cache_ttl()
    key = _conn_cache_key(host)
    if ttl > 0.0:
        now = time.monotonic()
        with _CONNECTED_CACHE_LOCK:
            expires = _CONNECTED_CACHE.get(key)
            if expires is not None and now < expires:
                return True
    try:
        result = subprocess.run(ssh_args() + ["-O", "check", host],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (subprocess.SubprocessError, OSError):
        invalidate_connection_cache(host)
        return False
    connected = result.returncode == 0
    if connected:
        if ttl > 0.0:
            with _CONNECTED_CACHE_LOCK:
                _CONNECTED_CACHE[key] = time.monotonic() + ttl
    else:
        invalidate_connection_cache(host)
    return connected


def close_master(host, timeout=5):
    """Best-effort close of a dead or requested ControlMaster socket."""
    invalidate_connection_cache(host)
    _discard_pooled_workers(host)
    try:
        result = subprocess.run(ssh_args() + ["-O", "exit", host],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except (subprocess.SubprocessError, OSError):
        return False
    return result.returncode == 0


def keepalive_active_sessions(timeout=5):
    """Refresh ControlPersist and clean dead sockets for already-connected servers only.

    Never opens login windows, never prompts for passwords, and never touches
    unconnected or currently-logging-in hosts.
    """
    try:
        names = configured_servers()
    except (LoginError, OSError):
        return {}
    results = {}
    for sname in names:
        host = "srv-" + sname
        if login_busy(host) or not is_connected(host):
            continue
        try:
            check = subprocess.run(
                ssh_args() + ["-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", host, "true"],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout + 2,
            )
        except subprocess.TimeoutExpired:
            invalidate_connection_cache(host)
            if not login_busy(host):
                close_master(host)
                results[sname] = "cleaned_dead"
            continue
        except (subprocess.SubprocessError, OSError):
            invalidate_connection_cache(host)
            results[sname] = "local_error"
            continue
        if check.returncode == 0:
            results[sname] = "alive"
        elif check.returncode == 255:
            invalidate_connection_cache(host)
            if not login_busy(host):
                close_master(host)
                results[sname] = "cleaned_dead"
        else:
            invalidate_connection_cache(host)
            results[sname] = "probe_failed"
    return results


def ssh_params(host):
    try:
        result = subprocess.run(ssh_args() + ["-G", host], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        raise LoginError("本地 ssh -G 读取工具 SSH 配置超过 10 秒没有返回；请检查本地 ssh 状态后重试。") from None
    except subprocess.SubprocessError as error:
        raise LoginError(f"读取工具 SSH 配置失败: {error}") from error
    except OSError as error:
        raise LoginError(f"无法执行本地 ssh: {error}") from error
    if result.returncode:
        raise LoginError("无法读取工具 SSH 配置: " + result.stderr.strip())
    values = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        if key in ("hostname", "port", "user"):
            values[key] = value
    return values


def classify_ssh_error(stderr):
    """Classify noninteractive SSH diagnostics, never login-window output."""
    text = stderr.lower()
    if "remote host identification has changed" in text or "host key verification failed" in text:
        return "host_key_error", "服务器主机密钥校验失败；先核实主机身份，不自动删除 known_hosts 记录。"
    if "could not resolve hostname" in text:
        return "dns_error", "无法解析服务器地址；检查工具 SSH 配置和本地网络。"
    if "connection refused" in text:
        return "connection_refused", "SSH 端口拒绝连接；检查地址、端口和服务器 SSH 服务。"
    if "connection timed out" in text or "operation timed out" in text:
        return "network_timeout", "SSH 连接超时；检查网络、VPN 和服务器可达性，重新输入密码不能解决此问题。"
    if "no route to host" in text or "network is unreachable" in text:
        return "network_unreachable", "网络不可达；检查本地网络、VPN 和路由。"
    if "permission denied (" in text or "authentication failed" in text or "too many authentication failures" in text:
        return "authentication_failed", "SSH 身份认证未通过；在独立登录窗口检查账号和认证提示，MCP 不读取窗口输出。"
    if any(value in text for value in ("broken pipe", "connection reset", "connection closed",
                                      "mux_client_request_session", "control socket connect")):
        return "connection_lost", "SSH 连接已失效或中断；先诊断，再由用户重新连接。"
    return None


def diagnose(server=None, timeout=3, probe_session=True):
    """Check one configured host; no login window, password prompt or writes."""
    name = resolve_server(server)
    host = "srv-" + name
    try:
        params = ssh_params(host)
    except LoginError as error:
        invalidate_connection_cache(host)
        return {"server": name, "endpoint": host, "state": "local_error", "summary": str(error)}
    result = {"server": name, "endpoint": f"{params['user']}@{params['hostname']}:{params['port']}"}

    def state(code, summary):
        return {**result, "state": code, "summary": summary}

    invalidate_connection_cache(host)
    if is_connected(host):
        if not probe_session:
            return state("session_present", "存在同工具各项目共享的复用连接；尚未验证服务器链路。")
        try:
            check = subprocess.run(ssh_args() + ["-T", "-o", "BatchMode=yes", "-o",
                                   f"ConnectTimeout={timeout}", host, "true"],
                                   stdin=subprocess.DEVNULL, capture_output=True,
                                   timeout=timeout + 1)
        except subprocess.TimeoutExpired:
            invalidate_connection_cache(host)
            _discard_pooled_workers(host)
            return state("connection_lost", "工具复用连接没有及时响应；链路可能失效，请检查网络后重新连接。")
        if check.returncode == 0:
            return state("connected", "工具连接及远程 Shell 响应正常，无需重新登录。")
        invalidate_connection_cache(host)
        _discard_pooled_workers(host)
        err = check.stderr.decode("utf-8", "replace")
        classified = classify_ssh_error(err)
        if classified:
            return state(*classified)
        return state("session_probe_failed", f"已存在复用连接，但远程 Shell 检查返回 {check.returncode}；检查服务器登录环境。")
    if login_busy(host):
        return state("login_pending", "登录窗口正在处理；请在已有窗口完成登录，不重复打开窗口。")
    try:
        with socket.create_connection((params["hostname"], int(params["port"])), timeout=timeout):
            pass
    except socket.gaierror:
        return state("dns_error", "无法解析服务器地址；检查工具 SSH 配置。")
    except (TimeoutError, socket.timeout):
        return state("network_timeout", "SSH 端口连接超时；检查网络、VPN 和服务器状态，不弹出登录窗口。")
    except ConnectionRefusedError:
        return state("connection_refused", "SSH 端口拒绝连接；检查地址、端口和 SSH 服务，不弹出登录窗口。")
    except OSError as error:
        return state("network_unreachable", f"网络连接失败（errno={error.errno}）；检查本地网络、VPN 和路由。")
    return state("needs_login", "SSH 端口可达，但没有本工具的复用连接；需要在独立窗口登录。端口可达不代表身份认证成功。")


def preflight(server=None):
    result = diagnose(server, probe_session=False)
    if result["state"] not in ("needs_login", "session_present", "login_pending"):
        raise LoginError(f"[{result['state']}] {result['endpoint']}\n{result['summary']}")
    return result


def window_stamp(host):
    return os.path.join(runtime_dir(), f"window-{host}.stamp")


def login_busy(host):
    with open(os.path.join(runtime_dir(), f"login-{host}.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        try:
            return time.time() - os.stat(window_stamp(host)).st_mtime < 15
        except FileNotFoundError:
            return False


def login_window_state(host):
    """Login-window evidence only, no network access.

    working  - a login window is running (connect.sh holds the login lock) or was just opened
    starting - a window was opened but has not started working yet (stamp exists but is stale)
    ended    - no window is visible (connect.sh removed the stamp on exit)
    """
    if login_busy(host):
        return "working"
    if os.path.exists(window_stamp(host)):
        return "starting"
    return "ended"


def launch_window(server):
    powershell = shutil.which("powershell.exe")
    distro = os.environ.get("WSL_DISTRO_NAME")
    if not powershell or not distro:
        raise LoginError("当前环境无法打开 Windows 登录窗口，请使用工具的一键连接入口。")
    path = subprocess.run(["wslpath", "-w", os.path.join(PROJECT_ROOT, "scripts", "connect.ps1")],
                          capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    user = pwd.getpwuid(os.getuid()).pw_name
    result = subprocess.run(
        [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", path,
         "-Server", server, "-Distribution", distro, "-WslUser", user],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=15)
    if result.returncode:
        raise LoginError(f"无法打开登录窗口（exit={result.returncode}），请使用工具的一键连接入口。")


def request_login(server):
    """Open once and return; a short local stamp covers window-startup races."""
    server = resolve_server(server)
    host = 'srv-' + server
    if is_connected(host):
        return 'session_present'
    with open(os.path.join(runtime_dir(), f'request-{host}.lock'), 'a') as gate:
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 'login_pending'
        if is_connected(host):
            return 'session_present'
        if login_busy(host):
            return 'login_pending'
        preflight(server)
        stamp = window_stamp(host)
        with open(stamp, 'w'):
            pass
        try:
            launch_window(server)
        except Exception:
            os.unlink(stamp)
            raise
        return 'login_pending'


def ensure_connected(server, timeout=120):
    """Open at most one login window; passwords never enter this process."""
    server = resolve_server(server)
    host = "srv-" + server
    if is_connected(host):
        return
    with open(os.path.join(runtime_dir(), f"request-{host}.lock"), "a") as gate:
        try:
            fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise LoginError("此服务器的登录窗口已在处理，请完成登录后重试；不会重复打开窗口。")
        if is_connected(host):
            return
        already_open = login_busy(host)
        if not already_open:
            preflight(server)
            stamp = window_stamp(host)
            with open(stamp, 'w'):
                pass
            try:
                launch_window(server)
            except Exception:
                os.unlink(stamp)
                raise
        deadline = time.monotonic() + timeout
        seen_login = already_open
        started = time.monotonic()
        while time.monotonic() < deadline:
            if is_connected(host):
                return
            window = login_window_state(host)
            if window == "working":
                seen_login = True
                started = time.monotonic()
            elif window == "ended" and seen_login:
                # 窗口退出与复用连接就绪之间可能只差一瞬间，补一次检查再下结论
                time.sleep(1)
                if is_connected(host):
                    return
                report = preflight(server)
                if report["state"] == "session_present":
                    return
                raise LoginError("[login_incomplete] 登录窗口已结束但没有建立连接，可能是认证失败或用户取消；请查看登录窗口，不自动重试。")
            elif time.monotonic() - started > 15:
                if window == "starting":
                    raise LoginError("[login_nostart] 还没有窗口开始工作的证据：登录窗口已打开，但连接脚本一直没有开始连接。请在窗口里完成登录；窗口若已关闭，请用工具的一键连接入口重新打开。")
                raise LoginError("[login_nostart] 还没有窗口开始工作的证据：没有登录窗口在运行。请使用工具的一键连接入口打开登录窗口后重试。")
            time.sleep(1)
        raise LoginError("仍未检测到连接。请在登录窗口完成密码输入，然后重试原操作；本次远程命令尚未执行。")


if __name__ == "__main__":
    try:
        action = sys.argv[1] if len(sys.argv) > 1 else "runtime"
        name = sys.argv[2] if len(sys.argv) > 2 else None
        if action == "runtime":
            print(runtime_dir())
        elif action == "config-dir":
            print(CONFIG_DIR)
        elif action == "ssh-config":
            print(SSH_CONFIG)
        elif action == "known-hosts":
            print(KNOWN_HOSTS)
        elif action == "state-dir":
            print(ensure_user_dir(STATE_DIR))
        elif action == "resolve-server":
            print(resolve_server(name))
        elif action == "preflight":
            preflight(name)
        else:
            raise LoginError(f"Unknown local action: {action}")
    except (LoginError, OSError, subprocess.TimeoutExpired) as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)
