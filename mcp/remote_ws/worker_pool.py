"""Persistent in-memory remote Python worker pool over existing SSH ControlMaster.

Zero remote files are written, zero remote packages are required, and no
background daemon is left running on the server (workers self-exit after idle
timeout or stdin EOF).
"""
import atexit
import base64
import hashlib
import json
import os
import select
import selectors
import shlex
import subprocess
import threading
import time

import local_connection as connection

MAX_WORKERS_PER_SERVER = 3
DEFAULT_IDLE_SEC = 120.0
MAX_IDLE_SEC = 3600.0
MAX_COMPILED_CACHE = 64
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_STDERR_BYTES = 16384

# Only read-only operations may transparently respawn ONCE when a stale cached
# worker fails immediately before executing the request. Mutations (edit,
# create, stop, or any unknown operation) are NEVER auto-retried.
READ_ONLY_OPS = frozenset({
    "list", "read", "search", "project", "outline", "jobs", "job", "tail",
})

# Remote NDJSON worker loop executed purely in memory via `python3 -S -B -u -c`.
WORKER_LOOP_TEMPLATE = r'''
import hashlib, io, json, os, select, sys
IDLE = __IDLE_SEC__
MAX_CACHE = __MAX_CACHE__
COMPILED = {}
proto_in = sys.stdin.buffer
proto_out = sys.stdout.buffer
in_fd = proto_in.fileno()
orig_in, orig_out, orig_err = sys.stdin, sys.stdout, sys.stderr
buf = bytearray()

def _write_all(data):
    mv = memoryview(data)
    while mv:
        n = proto_out.write(mv)
        if not n:
            raise BrokenPipeError('short write')
        mv = mv[n:]
    proto_out.flush()

def _read_line():
    while True:
        nl = buf.find(b'\n')
        if nl != -1:
            line = bytes(buf[:nl])
            del buf[:nl + 1]
            return line
        ready, _, _ = select.select([in_fd], [], [], IDLE)
        if not ready:
            return None
        chunk = os.read(in_fd, 65536)
        if not chunk:
            if not buf:
                return None
            line = bytes(buf)
            buf.clear()
            return line
        buf.extend(chunk)

while True:
    raw = _read_line()
    if raw is None:
        break
    if not raw.strip():
        continue
    req = json.loads(raw.decode('utf-8'))
    req_id = req['id']
    src = req.get('source')
    key = req.get('key')
    if src is not None:
        computed = hashlib.sha256(src.encode('utf-8')).hexdigest()[:16]
        if key is not None and key != computed:
            raise ValueError('source hash mismatch')
        key = computed
        if key not in COMPILED:
            if len(COMPILED) >= MAX_CACHE:
                COMPILED.pop(next(iter(COMPILED)))
            COMPILED[key] = compile(src, '<remote-' + key + '>', 'exec')
    code = COMPILED.get(key)
    if code is None:
        _write_all(json.dumps(
            {'id': req_id, 'rc': 1, 'out': '', 'err': 'missing compiled source'},
            ensure_ascii=False, separators=(',', ':'),
        ).encode('utf-8') + b'\n')
        continue
    in_buf = io.BytesIO(json.dumps(req['payload'], ensure_ascii=False).encode('utf-8'))
    out_buf = io.BytesIO()
    err_buf = io.BytesIO()
    fake_in = io.TextIOWrapper(in_buf, encoding='utf-8')
    fake_out = io.TextIOWrapper(out_buf, encoding='utf-8', write_through=True)
    fake_err = io.TextIOWrapper(err_buf, encoding='utf-8', write_through=True)
    rc = 0
    sys.stdin, sys.stdout, sys.stderr = fake_in, fake_out, fake_err
    try:
        exec(code, {'__name__': '__main__'})
    except SystemExit as exc:
        if isinstance(exc.code, int):
            rc = exc.code
        elif exc.code is None:
            rc = 0
        else:
            fake_err.write(str(exc.code) + '\n')
            rc = 1
    except Exception as exc:
        rc = 1
        fake_err.write(f'{type(exc).__name__}: {exc}\n')
    finally:
        try:
            fake_out.flush()
        except Exception:
            pass
        try:
            fake_err.flush()
        except Exception:
            pass
        sys.stdin, sys.stdout, sys.stderr = orig_in, orig_out, orig_err
    raw_out = out_buf.getvalue()
    raw_err = err_buf.getvalue()
    resp = {'id': req_id, 'rc': rc}
    try:
        resp['out'] = raw_out.decode('utf-8')
    except UnicodeDecodeError:
        import base64
        resp['out_b64'] = base64.b64encode(raw_out).decode('ascii')
    if raw_err:
        resp['err'] = raw_err.decode('utf-8', 'replace')
    _write_all(json.dumps(resp, ensure_ascii=False, separators=(',', ':')).encode('utf-8') + b'\n')
'''


def worker_idle_sec():
    """Return configured idle timeout in seconds; 0 disables the worker pool."""
    raw = os.environ.get("REMOTE_WS_WORKER_IDLE_SEC", "").strip()
    if not raw:
        return DEFAULT_IDLE_SEC
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if not (value > 0.0) or value == float("inf"):
        return 0.0
    return min(value, MAX_IDLE_SEC)


def _local_idle_margin(idle_sec):
    if idle_sec >= 10.0:
        return idle_sec - 5.0
    return max(0.05, idle_sec * 0.8)


def worker_source(idle_sec):
    return (
        WORKER_LOOP_TEMPLATE
        .replace("__IDLE_SEC__", repr(float(idle_sec)))
        .replace("__MAX_CACHE__", str(MAX_COMPILED_CACHE))
    )


def worker_command(server, idle_sec):
    return (
        connection.ssh_args()
        + ["-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
           "srv-" + server, "python3 -S -B -u -c " + shlex.quote(worker_source(idle_sec))]
    )


class _WorkerWriteError(Exception):
    def __init__(self, cause, sent, stderr):
        super().__init__(str(cause))
        self.cause = cause
        self.sent = sent
        self.stderr = stderr


class _WorkerEOF(Exception):
    def __init__(self, partial_out, stderr, sent, *, retryable=True):
        super().__init__("worker EOF")
        self.partial_out = partial_out
        self.stderr = stderr
        self.sent = sent
        self.retryable = retryable


class _Worker:
    """Single persistent SSH -> remote python3 NDJSON worker process."""

    def __init__(self, server, idle_sec):
        self.server = server
        self.idle_sec = float(idle_sec)
        self.cmd = worker_command(server, self.idle_sec)
        self.proc = subprocess.Popen(
            self.cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        try:
            os.set_blocking(self.proc.stdin.fileno(), False)
            os.set_blocking(self.proc.stdout.fileno(), False)
            os.set_blocking(self.proc.stderr.fileno(), False)
        except (AttributeError, OSError, ValueError):
            pass
        self.last_used = time.monotonic()
        self.known_keys = {}
        self._req_seq = 0
        self.dead = False

    def next_id(self):
        self._req_seq += 1
        return self._req_seq

    def remember_key(self, key):
        if key not in self.known_keys:
            if len(self.known_keys) >= MAX_COMPILED_CACHE:
                self.known_keys.pop(next(iter(self.known_keys)))
            self.known_keys[key] = True

    def is_usable(self, expected_idle_sec):
        if self.dead or self.proc.poll() is not None:
            return False
        if self.idle_sec != float(expected_idle_sec):
            return False
        if time.monotonic() - self.last_used >= _local_idle_margin(self.idle_sec):
            return False
        try:
            out_fd = self.proc.stdout.fileno()
            err_fd = self.proc.stderr.fileno()
            ready, _, _ = select.select([out_fd, err_fd], [], [], 0)
            if out_fd in ready:
                # Readable stdout while idle means EOF (exited) or stray output.
                return False
            if err_fd in ready:
                try:
                    chunk = os.read(err_fd, 4096)
                except BlockingIOError:
                    chunk = b"-"
                if not chunk:
                    return False
        except (OSError, ValueError):
            return False
        return True

    def _drain_stderr_now(self, err_fd, err_buf, wait_sec=0.0):
        deadline = time.monotonic() + wait_sec
        while True:
            try:
                chunk = os.read(err_fd, 4096)
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    ready, _, _ = select.select([err_fd], [], [], min(0.05, remaining))
                except (OSError, ValueError):
                    return
                if not ready:
                    continue
                try:
                    chunk = os.read(err_fd, 4096)
                except (BlockingIOError, OSError):
                    return
            except OSError:
                return
            if not chunk:
                return
            if len(err_buf) < MAX_STDERR_BYTES:
                err_buf.extend(chunk[:MAX_STDERR_BYTES - len(err_buf)])

    def wait_exit_code(self, wait_sec=0.15):
        rc = self.proc.poll()
        if rc is not None:
            return rc
        try:
            return self.proc.wait(timeout=wait_sec)
        except (subprocess.TimeoutExpired, OSError):
            return self.proc.poll()

    def call(self, req_bytes, timeout):
        """Write one NDJSON request line and read one NDJSON response line."""
        deadline = time.monotonic() + timeout
        mv = memoryview(req_bytes)
        sent = 0
        out_buf = bytearray()
        err_buf = bytearray()
        out_eof = False
        err_eof = False
        in_fd = self.proc.stdin.fileno()
        out_fd = self.proc.stdout.fileno()
        err_fd = self.proc.stderr.fileno()

        with selectors.DefaultSelector() as sel:
            sel.register(in_fd, selectors.EVENT_WRITE, "in")
            sel.register(out_fd, selectors.EVENT_READ, "out")
            sel.register(err_fd, selectors.EVENT_READ, "err")

            while True:
                nl = out_buf.find(b"\n")
                if nl != -1:
                    line = bytes(out_buf[:nl])
                    extra = bytes(out_buf[nl + 1:])
                    if out_eof or extra or sent < len(mv):
                        self.dead = True
                    return line, bytes(err_buf), extra
                if out_eof:
                    if not err_eof:
                        rem = max(0.0, min(0.15, deadline - time.monotonic()))
                        self._drain_stderr_now(err_fd, err_buf, wait_sec=rem)
                    raise _WorkerEOF(bytes(out_buf), bytes(err_buf), sent)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._drain_stderr_now(err_fd, err_buf, wait_sec=0.0)
                    raise subprocess.TimeoutExpired(self.cmd, timeout)
                events = sel.select(min(0.2, remaining))
                for key, _ in events:
                    tag = key.data
                    if tag == "in":
                        try:
                            n = os.write(in_fd, mv[sent:sent + 65536])
                        except BlockingIOError:
                            continue
                        except OSError as exc:
                            self._drain_stderr_now(err_fd, err_buf, wait_sec=0.1)
                            raise _WorkerWriteError(exc, sent, bytes(err_buf)) from exc
                        if not n:
                            self._drain_stderr_now(err_fd, err_buf, wait_sec=0.1)
                            raise _WorkerWriteError(BrokenPipeError("short write"), sent, bytes(err_buf))
                        sent += n
                        if sent >= len(mv):
                            sel.unregister(in_fd)
                    elif tag == "out":
                        try:
                            chunk = os.read(out_fd, 65536)
                        except BlockingIOError:
                            continue
                        except OSError:
                            chunk = b""
                        if not chunk:
                            out_eof = True
                            sel.unregister(out_fd)
                        else:
                            out_buf.extend(chunk)
                            if len(out_buf) > MAX_RESPONSE_BYTES:
                                self.dead = True
                                raise _WorkerEOF(b"", bytes(err_buf), sent, retryable=False)
                    elif tag == "err":
                        try:
                            chunk = os.read(err_fd, 65536)
                        except BlockingIOError:
                            continue
                        except OSError:
                            chunk = b""
                        if not chunk:
                            err_eof = True
                            sel.unregister(err_fd)
                        elif len(err_buf) < MAX_STDERR_BYTES:
                            err_buf.extend(chunk[:MAX_STDERR_BYTES - len(err_buf)])

    def close(self, *, graceful=False):
        self.dead = True
        proc = self.proc
        if proc is None:
            return
        if graceful:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
        if proc.poll() is None:
            try:
                if graceful:
                    proc.terminate()
                    proc.wait(timeout=0.5)
                else:
                    proc.kill()
                    proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except (OSError, subprocess.SubprocessError):
                    pass
            except (OSError, subprocess.SubprocessError):
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class _ServerPool:
    """Thread-safe bounded pool of persistent workers for one server."""

    def __init__(self, server, max_workers=MAX_WORKERS_PER_SERVER):
        self.server = server
        self.max_workers = max_workers
        self._cond = threading.Condition()
        self._idle = []
        self._active = 0
        self._closed = False

    def acquire(self, idle_sec, deadline, timeout, *, force_fresh=False):
        stale = []
        worker = None
        from_pool = False
        with self._cond:
            while True:
                if self._closed:
                    raise RuntimeError("worker pool closed")
                if not force_fresh:
                    while self._idle:
                        candidate = self._idle.pop()
                        if candidate.is_usable(idle_sec):
                            worker = candidate
                            from_pool = True
                            self._active += 1
                            break
                        stale.append(candidate)
                    if worker is not None:
                        break
                if self._active < self.max_workers:
                    self._active += 1
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(
                        worker_command(self.server, idle_sec), timeout)
                self._cond.wait(timeout=remaining)
        for dead in stale:
            dead.close(graceful=False)
        if worker is not None:
            return worker, from_pool
        try:
            worker = _Worker(self.server, idle_sec)
        except BaseException:
            with self._cond:
                self._active -= 1
                self._cond.notify()
            raise
        return worker, False

    def release(self, worker, *, reusable):
        close_now = None
        with self._cond:
            self._active -= 1
            if (reusable and not self._closed and not worker.dead
                    and len(self._idle) < self.max_workers):
                worker.last_used = time.monotonic()
                self._idle.append(worker)
            else:
                close_now = worker
            self._cond.notify()
        if close_now is not None:
            close_now.close(graceful=reusable)

    def drain_idle(self, *, mark_closed=False):
        with self._cond:
            if mark_closed:
                self._closed = True
            workers = list(self._idle)
            self._idle.clear()
            self._cond.notify_all()
        return workers


_POOLS_LOCK = threading.Lock()
_POOLS = {}


def _pool_key(server):
    scope = os.environ.get("REMOTE_WS_SOCKET_SCOPE", "tool").strip().lower()
    return (connection.SSH_CONFIG, scope, server)


def _get_pool(server):
    key = _pool_key(server)
    with _POOLS_LOCK:
        pool = _POOLS.get(key)
        if pool is None or pool._closed:
            pool = _ServerPool(server)
            _POOLS[key] = pool
        return pool


def _close_workers_gracefully(workers):
    """Close stdin on all workers first so remote loops exit in parallel."""
    for worker in workers:
        worker.dead = True
        if worker.proc is not None and worker.proc.stdin is not None:
            try:
                worker.proc.stdin.close()
            except OSError:
                pass
    for worker in workers:
        worker.close(graceful=True)


def discard_server(server):
    """Evict and close all idle pooled workers for one server."""
    with _POOLS_LOCK:
        matching = [pool for key, pool in _POOLS.items() if key[2] == server]
    workers = []
    for pool in matching:
        workers.extend(pool.drain_idle(mark_closed=False))
    if workers:
        _close_workers_gracefully(workers)


def shutdown_all():
    """Gracefully close all pooled workers across all servers."""
    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    workers = []
    for pool in pools:
        workers.extend(pool.drain_idle(mark_closed=True))
    if workers:
        _close_workers_gracefully(workers)


def execute(server, payload, timeout=120, *, source, idle_sec=None):
    """Run one remote JSON operation via the persistent worker pool.

    Returns `(returncode, stdout_bytes, stderr_bytes)` matching one-shot
    subprocess semantics, or raises `subprocess.TimeoutExpired`.
    """
    if idle_sec is None:
        idle_sec = worker_idle_sec()
    op = payload.get("operation")
    source_key = hashlib.sha256(source.encode("utf-8")).hexdigest()[:16]
    deadline = time.monotonic() + timeout
    can_retry_stale = op in READ_ONLY_OPS

    for attempt in range(2):
        pool = _get_pool(server)
        force_fresh = attempt > 0
        try:
            worker, from_pool = pool.acquire(idle_sec, deadline, timeout, force_fresh=force_fresh)
        except RuntimeError:
            # Pool was closed concurrently by shutdown_all(); retry acquire once on fresh pool.
            pool = _get_pool(server)
            worker, from_pool = pool.acquire(idle_sec, deadline, timeout, force_fresh=True)

        req_id = worker.next_id()
        include_source = source_key not in worker.known_keys
        request = {"id": req_id, "key": source_key, "payload": payload}
        if include_source:
            request["source"] = source
        req_bytes = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        reusable = False
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(worker.cmd, timeout)
            line, stderr_bytes, extra = worker.call(req_bytes, remaining)
        except subprocess.TimeoutExpired:
            pool.release(worker, reusable=False)
            raise
        except _WorkerWriteError as err:
            rc = worker.wait_exit_code()
            pool.release(worker, reusable=False)
            stderr_text = err.stderr.decode("utf-8", "replace")
            classified = connection.classify_ssh_error(stderr_text)
            if (can_retry_stale and from_pool and attempt == 0
                    and err.sent < len(req_bytes)
                    and rc != 255 and classified is None):
                continue
            return (rc if rc is not None else 1), b"", err.stderr
        except _WorkerEOF as err:
            rc = worker.wait_exit_code()
            pool.release(worker, reusable=False)
            stderr_text = err.stderr.decode("utf-8", "replace")
            classified = connection.classify_ssh_error(stderr_text)
            if (err.retryable and can_retry_stale and from_pool and attempt == 0
                    and not err.partial_out and rc == 0 and classified is None):
                continue
            return (rc if rc is not None else 1), err.partial_out, err.stderr
        except BaseException:
            pool.release(worker, reusable=False)
            raise

        try:
            frame = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            pool.release(worker, reusable=False)
            return 1, b"", stderr_bytes

        if (not isinstance(frame, dict) or frame.get("id") != req_id
                or (not isinstance(frame.get("out"), str)
                    and not isinstance(frame.get("out_b64"), str))):
            pool.release(worker, reusable=False)
            return 1, b"", stderr_bytes

        if "out_b64" in frame:
            try:
                out_bytes = base64.b64decode(frame["out_b64"], validate=True)
            except (ValueError, TypeError):
                pool.release(worker, reusable=False)
                return 1, b"", stderr_bytes
        else:
            out_bytes = frame["out"].encode("utf-8")

        frame_err = frame.get("err")
        if isinstance(frame_err, str) and frame_err:
            stderr_bytes = stderr_bytes + frame_err.encode("utf-8")

        rc = frame.get("rc", 0)
        if not isinstance(rc, int):
            rc = 1

        if include_source:
            worker.remember_key(source_key)
        reusable = not worker.dead and not extra
        pool.release(worker, reusable=reusable)
        return rc, out_bytes, stderr_bytes

    return 1, b"", b""


atexit.register(shutdown_all)
