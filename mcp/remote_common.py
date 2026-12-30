"""Shared in-memory remote path and file safety helpers."""

# This source uses only modules already in the remote Python standard library.
SOURCE = r'''
import os, sys, json, stat

class _LazyMod:
    __slots__ = ('_n', '_m')
    def __init__(self, n):
        self._n = n
        self._m = None
    def __getattr__(self, k):
        m = self._m
        if m is None:
            m = __import__(self._n)
            self._m = m
        return getattr(m, k)

hashlib = _LazyMod('hashlib')
codecs = _LazyMod('codecs')
difflib = _LazyMod('difflib')
LIMIT = 4 * 1024 * 1024
CAP = 24000
published = False

def under(p, r):
    return p == r or p.startswith(r.rstrip('/') + '/')

def _normalize(p):
    if not isinstance(p, str) or not p or '\x00' in p:
        raise ValueError('无效路径')
    if p == '~' or p.startswith('~/'):
        p = roots[0] + p[1:]
    if not p.startswith('/'):
        p = roots[0] + '/' + p
    p = os.path.normpath(p)
    if not any(under(p, r) for r in roots):
        raise ValueError('路径越界：只允许配置的代码、数据和临时目录')
    return p

def guarded(p):
    p = _normalize(p)
    real = os.path.realpath(p, strict=True)
    if not any(under(real, r) for r in roots):
        raise ValueError('符号链接目标越界')
    for area in ('/home', '/data'):
        if under(real, area) and not any(under(real, r) for r in roots[:2]):
            raise ValueError('禁止访问其他用户目录')
    if any(under(real, r) for r in roots[2:]) and os.stat(real).st_uid != os.getuid():
        raise ValueError('临时文件或目录不属于当前服务器用户')
    return real

def guarded_parent(p, create_parents=False):
    p = _normalize(p)
    name = os.path.basename(p)
    parent_path = os.path.dirname(p)
    if not name or name in ('.', '..') or any(p == r.rstrip('/') for r in roots):
        raise ValueError('目标路径不能是根目录')
    if not any(under(parent_path, r) for r in roots):
        raise ValueError('父目录越界：只允许配置的代码、数据和临时目录')
    if not create_parents:
        real_parent = guarded(parent_path)
        fd = directory(real_parent)
        try:
            if any(under(real_parent, r) for r in roots[2:]) and os.fstat(fd).st_uid != os.getuid():
                raise ValueError('临时目录不属于当前服务器用户')
            return fd, real_parent, name
        except BaseException:
            os.close(fd)
            raise
    missing = []
    probe = parent_path
    while not os.path.lexists(probe):
        head, tail = os.path.split(probe)
        if not tail or head == probe:
            break
        missing.append(tail)
        probe = head
        if not any(under(probe, r) for r in roots):
            raise ValueError('父目录根不存在或越界')
    real_base = guarded(probe)
    missing.reverse()
    fd = directory(real_base)
    current = real_base
    try:
        if any(under(current, r) for r in roots[2:]) and os.fstat(fd).st_uid != os.getuid():
            raise ValueError('临时目录不属于当前服务器用户')
        for part in missing:
            candidate = os.path.normpath(current + '/' + part)
            if not any(under(candidate, r) for r in roots):
                raise ValueError('父目录越界')
            for area in ('/home', '/data'):
                if under(candidate, area) and not any(under(candidate, r) for r in roots[:2]):
                    raise ValueError('禁止访问其他用户目录')
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            current = candidate
            if any(under(current, r) for r in roots[2:]) and os.fstat(fd).st_uid != os.getuid():
                raise ValueError('临时目录不属于当前服务器用户')
        return fd, current, name
    except BaseException:
        os.close(fd)
        raise

def directory(p):
    # Walk the canonical path with O_NOFOLLOW: ancestor replacement cannot
    # redirect an operation through a symlink after realpath validation.
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in p.split('/'):
            if part:
                new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = new
        return fd
    except BaseException:
        os.close(fd)
        raise

def opened(p):
    parent = directory(os.path.dirname(p))
    try:
        fd = os.open(os.path.basename(p), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        s = os.fstat(fd)
        if not stat.S_ISREG(s.st_mode):
            os.close(fd)
            raise ValueError('只支持普通文件')
        if any(under(p, r) for r in roots[2:]) and s.st_uid != os.getuid():
            os.close(fd)
            raise ValueError('临时文件不属于当前服务器用户')
        return parent, os.fdopen(fd, 'rb')
    except BaseException:
        os.close(parent)
        raise

def identity(s):
    return dict(device=s.st_dev, inode=s.st_ino, size=s.st_size,
                mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)

def meta(s):
    return dict(size=s.st_size, mtime_ns=s.st_mtime_ns)

def same(f, p, parent, before):
    return identity(os.fstat(f.fileno())) == before and identity(os.stat(os.path.basename(p), dir_fd=parent, follow_symlinks=False)) == before

def emit(value):
    sys.stdout.buffer.write(json.dumps(value, ensure_ascii=False).encode('utf-8') + b'\n')
    sys.stdout.buffer.flush()
'''
