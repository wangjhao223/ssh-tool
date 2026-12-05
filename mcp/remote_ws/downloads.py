"""Download destination selection, detached launch and request handlers."""
import hashlib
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
from .download_state import (
    ACTIVE, ROW_KEYS, active_lock, alive, atomic_state, busy_report, downloads_dir,
    integer, jobs_dir, load_state, pid_identity, report, report_state, safe_local,
    task_path, verbosity, verify_local_file,
)
from .paths import request_path, roots_config
from .validation import FileToolError


MAX_TEXT = 24000


def destination(server, remote_path, local_path):
    base = downloads_dir()
    if local_path:
        if not isinstance(local_path, str) or '\x00' in local_path:
            raise FileToolError('本地路径无效')
        # Accept native Windows paths as well as WSL absolute/task-download paths.
        if re.match(r'^[A-Za-z]:[\\/]', local_path):
            local_path = subprocess.run(['wslpath', '-u', local_path], capture_output=True,
                                        text=True, check=True, timeout=10).stdout.strip()
        p = Path(local_path)
        if not p.is_absolute():
            p = base / p
    else:
        p = base / server / remote_path.lstrip('/')
    p = safe_local(p, create=True)
    if '.jobs' in p.relative_to(base).parts:
        raise FileToolError('不能使用下载任务内部目录 .jobs')
    if os.path.lexists(p):
        raise FileToolError('目标已存在，不自动覆盖')
    return p


def start_worker(state, lock_fd):
    state.update(launcher_pid=os.getpid(), launcher_token=pid_identity(os.getpid()), launch_at=time.time())
    atomic_state(state)
    process = subprocess.Popen([sys.executable, '-B', str(Path(config.PROJECT_ROOT) / 'mcp' / 'download_worker.py'),
                                state['task_id'], str(lock_fd)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True, pass_fds=(lock_fd,))
    # Worker initializes its PID state. Wait only for the local handoff, never
    # for remote metadata or the actual download.
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with open(task_path(state['task_id']), encoding='utf-8') as f:
            current = json.load(f)
        if current.get('pid') == process.pid:
            return report(current)
        if process.poll() is not None:
            raise FileToolError('本地下载进程启动失败；任务状态保留')
        time.sleep(.02)
    return report(state)


def download_file(args, *, login=None, launch_worker=None, resolve_roots=None, resolve_path=None):
    login = transport.ensure_login if login is None else login
    launch_worker = start_worker if launch_worker is None else launch_worker
    resolve_roots = roots_config if resolve_roots is None else resolve_roots
    resolve_path = request_path if resolve_path is None else resolve_path
    context = config.resolve_context(args.get('server'))
    server = context['SERVER']
    roots = resolve_roots(context=context)
    remote = resolve_path(args.get('remote_path'), roots)
    task_id = uuid.uuid4().hex
    fd = active_lock(task_id)
    if fd is None:
        return busy_report(task_id)
    try:
        target = destination(server, remote, args.get('local_path'))
        login(server)
        partial = safe_local(jobs_dir() / (task_id + '.part'))
        with open(partial, 'xb'):
            pass
        state = dict(task_id=task_id, server=server, remote_path=remote, roots=roots,
                     local_path=str(target), partial_path=str(partial), state='starting', phase='starting',
                     downloaded_bytes=0, total_size=None, partial_sha256=hashlib.sha256(b'').hexdigest(),
                     created_at=time.time(), updated_at=time.time(), identity=None)
        return launch_worker(state, fd)
    finally:
        os.close(fd)


def download_query(args):
    if not isinstance(args, dict) or 'action' not in args:
        raise FileToolError('action 必填，且必须是 list 或 status')
    action = args['action']
    if not isinstance(action, str):
        raise FileToolError('action 必须是 list 或 status')
    types = dict(state=str, offset=int, limit=int, task_id=str, wait_sec=int,
                 verbose=bool, verify_local=bool)
    for key, value in args.items():
        if key in types and type(value) is not types[key]:
            raise FileToolError(f'{key} 类型无效')
    if action == 'list':
        allowed = {'action', 'state', 'offset', 'limit', 'verbose'}
        if set(args) - allowed:
            raise FileToolError('action=list 仅接受 state/offset/limit/verbose')
        return list_downloads({key: value for key, value in args.items() if key != 'action'})
    if action == 'status':
        allowed = {'action', 'task_id', 'wait_sec', 'verbose', 'verify_local'}
        if set(args) - allowed:
            raise FileToolError('action=status 仅接受 task_id/wait_sec/verbose/verify_local')
        if 'task_id' not in args:
            raise FileToolError('action=status 时 task_id 必填')
        return download_status({key: value for key, value in args.items() if key != 'action'})
    raise FileToolError('action 必须是 list 或 status')


def download_status(args):
    verbose = verbosity(args)
    wait = integer(args, 'wait_sec', 0, 0, 10)
    verify = args.get('verify_local', False)
    if type(verify) is not bool:
        raise FileToolError('verify_local 必须是布尔值')
    deadline = time.monotonic() + wait
    while True:
        state = load_state(args.get('task_id'))
        if state['state'] not in ACTIVE or time.monotonic() >= deadline:
            result = report_state(state, verbose)
            if verify:
                result['local_verification'] = verify_local_file(state)
            return json.dumps(result, ensure_ascii=False, separators=(',', ':'))
        time.sleep(min(.2, max(0, deadline-time.monotonic())))


def list_downloads(args):
    verbose = verbosity(args)
    limit = integer(args, 'limit', 5, 1, 100)
    offset = integer(args, 'offset', 0, 0, 2**63-1)
    wanted = args.get('state')
    if wanted is not None and wanted not in ACTIVE | {'completed', 'cancelled', 'interrupted'}:
        raise FileToolError('无效下载状态')
    records, unreadable = [], []
    for path in jobs_dir().glob('*.json'):
        if not re.fullmatch('[a-f0-9]{32}', path.stem):
            continue
        try:
            state = load_state(path.stem)
            if wanted is None or state['state'] == wanted:
                records.append(state)
        except (OSError, ValueError, KeyError, TypeError, FileToolError):
            unreadable.append(path.stem)
    records.sort(key=lambda s: (s.get('created_at', 0), s['task_id']), reverse=True)
    rows = []
    for state in records[offset:offset+limit]:
        row = report_state(state, verbose)
        keys = ROW_KEYS + (('created_at','updated_at') if verbose else ())
        projected = {k: row[k] for k in keys if k in row}
        if state['state'] in ('interrupted', 'cancelled') and row.get('message'):
            projected['message'] = row['message']
        rows.append(projected)
        if len(json.dumps(rows, ensure_ascii=False)) > MAX_TEXT - 2000:
            rows.pop()
            break
    next_offset = offset + len(rows)
    return json.dumps(dict(tasks=rows, total=len(records),
        next_offset=next_offset if next_offset < len(records) else None,
        unreadable_task_ids=unreadable[:100]), ensure_ascii=False, separators=(',', ':'))


def download_control(args, *, login=None, launch_worker=None, resolve_roots=None, resolve_path=None):
    if not isinstance(args, dict):
        raise FileToolError('下载控制参数必须是对象')
    action = args.get('action')
    if not isinstance(action, str) or action not in ('start', 'cancel', 'resume'):
        raise FileToolError('action 必填，且必须是 start/cancel/resume')
    allowed = {'action', 'remote_path', 'server', 'local_path'} if action == 'start' else {'action', 'task_id'}
    if set(args) - allowed:
        raise FileToolError(f'action={action} 不接受其他分支或未知参数')
    required = 'remote_path' if action == 'start' else 'task_id'
    if required not in args:
        raise FileToolError(f'action={action} 时 {required} 必填')
    for key, value in args.items():
        if not isinstance(value, str):
            raise FileToolError(f'{key} 必须是字符串')
    if not args[required] or '\x00' in args[required]:
        raise FileToolError(f'{required} 无效')
    if action == 'start':
        return download_file({key: value for key, value in args.items() if key != 'action'},
                             login=login, launch_worker=launch_worker,
                             resolve_roots=resolve_roots, resolve_path=resolve_path)
    login = transport.ensure_login if login is None else login
    launch_worker = start_worker if launch_worker is None else launch_worker
    task_id = args['task_id']
    state = load_state(task_id)
    if action == 'cancel':
        if state['state'] in ACTIVE and alive(state):
            # Signal the worker itself. Its handler closes its SSH child;
            # never signal a master connection or an unverified process group.
            if not hasattr(os, 'pidfd_open') or not hasattr(signal, 'pidfd_send_signal'):
                raise FileToolError('本地 WSL 不支持安全 pidfd 取消，未向数字 PID 发送信号')
            try:
                pidfd = os.pidfd_open(state['pid'])
            except ProcessLookupError:
                return report(load_state(task_id))
            try:
                if alive(state):
                    signal.pidfd_send_signal(pidfd, signal.SIGTERM)
            except ProcessLookupError:
                pass
            finally:
                os.close(pidfd)
            return download_status(dict(task_id=task_id, wait_sec=2))
        return report(state)
    if state['state'] == 'completed':
        raise FileToolError('任务已经完成')
    fd = active_lock(task_id)
    if fd is None:
        return busy_report(task_id)
    try:
        state = load_state(task_id)
        if state['state'] in ACTIVE:
            raise FileToolError('任务仍在运行')
        safe_local(state['local_path'], create=True)
        if os.path.lexists(state['local_path']):
            raise FileToolError('目标已存在，不自动覆盖')
        safe_local(state['partial_path'])
        login(state['server'])
        state.update(state='starting', phase='verifying_local', verified_bytes=0,
                     pid=None, pid_token=None, message='后台校验后手动续传',
                     speed_bytes_sec=None, eta_sec=None)
        return launch_worker(state, fd)
    finally:
        os.close(fd)
