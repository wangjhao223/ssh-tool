"""Zero-deployment in-memory remote resumable upload source (protocol 1)."""
import remote_common

UPLOAD_OPERATION_SOURCE = remote_common.SOURCE + r'''
import re, shutil

_PART_RE = re.compile(r'^\.remote-ws-upload-[a-f0-9]{32}\.part$')

def _read_json_line():
    line = sys.stdin.buffer.readline(65536)
    if not line or not line.endswith(b'\n'):
        raise ValueError('上传协议 JSON 行缺失或过长')
    value = json.loads(line.decode('utf-8'))
    if not isinstance(value, dict):
        raise ValueError('上传协议 JSON 行必须是对象')
    return value

def upload_operation(a):
    global published, roots
    if a.get('operation') != 'upload' or a.get('protocol') != 1:
        raise ValueError('不支持的上传协议或操作')
    roots = a.get('roots')
    if (not isinstance(roots, list) or len(roots) < 2
            or not all(isinstance(r, str) and r.startswith('/') for r in roots)):
        raise ValueError('无效根目录配置')
    part_name = a.get('part_name')
    if not isinstance(part_name, str) or not _PART_RE.fullmatch(part_name):
        raise ValueError('无效远端部分文件名')
    total_size = a.get('total_size')
    if type(total_size) is not int or total_size < 0:
        raise ValueError('total_size 必须是非负整数')
    create_parents = a.get('create_parents', False)
    executable = a.get('executable', False)
    resume = a.get('resume', False)
    if type(create_parents) is not bool or type(executable) is not bool or type(resume) is not bool:
        raise ValueError('create_parents/executable/resume 必须是布尔值')

    parent_fd, real_parent, target_name = guarded_parent(a.get('path'), create_parents=create_parents)
    part_fd = None
    created_empty = False
    bytes_written = 0
    try:
        try:
            os.stat(target_name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError('远端目标已存在，不自动覆盖')

        target_path = os.path.normpath(real_parent + '/' + target_name)
        if not resume:
            try:
                part_fd = os.open(
                    part_name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent_fd,
                )
            except FileExistsError:
                raise ValueError('远端临时部分文件已存在，不自动覆盖') from None
            created_empty = True
        else:
            try:
                part_fd = os.open(
                    part_name,
                    os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent_fd,
                )
                created_empty = True
            except FileExistsError:
                part_fd = os.open(
                    part_name,
                    os.O_RDWR | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=parent_fd,
                )

        st = os.fstat(part_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('远端部分文件不是普通文件')
        if st.st_uid != os.getuid():
            raise ValueError('远端部分文件不属于当前服务器用户')
        if st.st_nlink != 1:
            raise ValueError('远端部分文件存在多个硬链接')
        if st.st_size > total_size:
            raise ValueError('远端部分文件大于本地源文件，拒绝续传')

        remote_offset = st.st_size
        remaining = total_size - remote_offset
        if shutil.disk_usage(real_parent).free < remaining + 1024 * 1024:
            raise ValueError('远端磁盘空间不足')

        h = hashlib.sha256()
        os.lseek(part_fd, 0, os.SEEK_SET)
        left_hash = remote_offset
        while left_hash:
            chunk = os.read(part_fd, min(1024 * 1024, left_hash))
            if not chunk:
                raise ValueError('远端部分文件在校验期间截短')
            h.update(chunk)
            left_hash -= len(chunk)

        emit(dict(
            ok=True,
            protocol=1,
            ready=True,
            path=target_path,
            offset=remote_offset,
            prefix_sha256=h.hexdigest(),
            remaining=remaining,
        ))

        os.lseek(part_fd, remote_offset, os.SEEK_SET)
        left = remaining
        while left:
            chunk = sys.stdin.buffer.read(min(1024 * 1024, left))
            if not chunk:
                os.fsync(part_fd)
                raise ValueError('上传字节流中断，远端部分文件已保留；可手动续传')
            view = memoryview(chunk)
            pos = 0
            while pos < len(chunk):
                written = os.write(part_fd, view[pos:])
                if written <= 0:
                    os.fsync(part_fd)
                    raise ValueError('远端写入失败，部分文件已保留；可手动续传')
                pos += written
            h.update(chunk)
            left -= len(chunk)
            bytes_written += len(chunk)

        os.fsync(part_fd)
        trailer = _read_json_line()
        if trailer.get('abort'):
            raise ValueError('上传已中止，远端部分文件已保留；可手动续传')
        if trailer.get('stable') is not True:
            raise ValueError('本地源文件在传输期间发生变化，不发布最终文件')
        digest = h.hexdigest()
        if trailer.get('sha256') != digest:
            raise ValueError('远端 SHA-256 校验失败，不发布最终文件')

        mode = 0o755 if executable else 0o644
        os.fchmod(part_fd, mode)
        os.fsync(part_fd)
        try:
            os.link(part_name, target_name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd, follow_symlinks=False)
        except FileExistsError:
            raise ValueError('远端目标已存在，不自动覆盖') from None
        published = True
        os.fsync(parent_fd)
        try:
            os.unlink(part_name, dir_fd=parent_fd)
        except OSError:
            pass
        return dict(protocol=1, published=True, path=target_path, size=total_size, sha256=digest)
    finally:
        if part_fd is not None:
            if not published:
                if created_empty and bytes_written == 0:
                    try:
                        os.unlink(part_name, dir_fd=parent_fd)
                    except OSError:
                        pass
                else:
                    try:
                        os.fsync(part_fd)
                    except OSError:
                        pass
            os.close(part_fd)
        os.close(parent_fd)
'''

REMOTE_SOURCE = UPLOAD_OPERATION_SOURCE + r'''
try:
    header = _read_json_line()
    value = upload_operation(header)
    emit(dict(ok=True, **value))
except Exception as error:
    emit(dict(ok=False, error=str(error), uncertain=published))
    sys.exit(1)
'''
