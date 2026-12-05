import re
import shlex


WRITE_EXEMPT_ROOTS = ("/tmp", "/var/tmp", "/dev/shm")
DEVICE_TARGETS = ("/dev/null", "/dev/zero", "/dev/full", "/dev/stdout",
                  "/dev/stderr", "/dev/tty", "/dev/fd", "/proc/self/fd")
SYSTEM_COMMANDS = {"sudo", "doas", "apt", "apt-get", "aptitude", "dpkg", "snap", "systemctl", "service",
                   "crontab", "shutdown", "reboot", "useradd", "usermod", "userdel", "passwd", "fdisk",
                   "parted", "mknod", "losetup", "swapon", "swapoff", "sysctl", "exportfs", "iptables",
                   "ufw", "mount", "umount"}
MKFS_RE = re.compile(r"mkfs(?:\.\w+)?")
SHELL_RE = re.compile(r"(?:ba|z|da)?sh")
PROC_SUBST_RE = re.compile(r"(?:ba|z|da)?sh\s+<\(")
REDIRECT_RE = re.compile(r"(\d*&>>|\d*&>|\d*>>|\d*>\||\d*>)(\s*)([^\s;|&()]+)")
PIP_EXE_RE = re.compile(r"\S*pip3?")
TAR_LONG_MODES = {"--create": "c", "--extract": "x", "--get": "x", "--list": "t",
                  "--update": "u", "--append": "r", "--delete": "d"}
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_]\w*=")
OP_TOKENS = {"|", "||", "|&", "&&", ";", "(", ")", "&"}
SKIP_TOKENS = {">", ">>", ">|", "&>", "&>>", "<", "<<", "<<<", ">&", "<&"}
WRAPPERS = {"nice", "env", "timeout", "command", "builtin", "stdbuf", "nohup", "setsid"}
WRITE_ALL_ARGS = {"rm", "mv", "mkdir", "rmdir", "touch", "shred", "chattr", "truncate", "fallocate", "setfacl"}
WRITE_SKIP_FIRST = {"chmod", "chown", "chgrp"}   # 第一个位置参数是模式/属主，不是路径
WRITE_LAST_ARG = {"cp", "ln", "scp", "rsync", "install"}
GZIP_CMDS = {"gzip", "gunzip", "bzip2", "bunzip2", "xz", "unxz", "zstd", "unzstd"}
FIND_WRITE_FLAGS = {"delete", "exec", "execdir", "ok", "okdir"}
CONSUMES = {
    "curl": {"-o", "--output"},
    "wget": {"-O", "--output-document"},
    "unzip": {"-d"},
    "mktemp": {"-p", "--tmpdir"},
    "truncate": {"-s", "--size"},
    "fallocate": {"-l", "--length"},
    "setfacl": {"-m", "-x", "-d", "--modify", "--remove"},
    "git": {"-C"},
    "nice": {"-n"},
    "mkdir": {"-m", "--mode"},
}


def is_under(path, roots):
    return any(path == r or path.startswith(r + "/") for r in roots)


def norm_path(token, cwd, config):
    c = config
    token = (token or "").strip().strip("'\"")
    if not token or token == ".":
        return cwd
    if token == "~" or token.startswith("~/"):
        p = c["CODE_ROOT"] + token[1:]
    elif token.startswith("~"):
        p = "/home/" + token[1:]        # ~其他用户：按越界处理
    elif token.startswith("/"):
        p = token
    else:
        p = (cwd.rstrip("/") or "/") + "/" + token
    parts = []
    for part in p.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/" + "/".join(parts)


def split_tokens(command):
    lex = shlex.shlex(command, posix=True, punctuation_chars="|&;()")
    lex.whitespace_split = True
    lex.commenters = ""
    try:
        return list(lex)
    except ValueError:
        return command.split()


def tar_write_targets(toks):
    """解析 tar 参数，返回 (种类, 目标) 列表：打包/改档写 -f 目标，解包写 -C 目录或 cwd。"""
    modes, fval, cval, pos = "", None, None, []
    i = 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if t == "--":
            pos.extend(toks[i:])
            break
        if t.startswith("--"):
            # 长选项单独解析，不逐字母累加；未知长选项直接忽略。
            name, sep, value = t.partition("=")
            if name in ("--file", "--directory"):
                if not sep:
                    value = toks[i] if i < len(toks) else None
                    i += 1
                if name == "--file":
                    fval = value
                else:
                    cval = value
            elif name in TAR_LONG_MODES:
                modes += TAR_LONG_MODES[name]
            continue
        if (t.startswith("-") and len(t) > 1) or (re.fullmatch(r"[A-Za-z]+", t) and not pos and not modes):
            body = t[1:] if t.startswith("-") else t
            for j, ch in enumerate(body):
                if ch in "fC":
                    rest = body[j + 1:]
                    if not rest and i < len(toks):
                        rest = toks[i]
                        i += 1
                    if ch == "f":
                        fval = rest
                    else:
                        cval = rest
                    break
                modes += ch
            continue
        pos.append(t)
    out = []
    if any(m in modes for m in "crud") and fval:
        out.append(("tar 归档", fval))
    elif "x" in modes:
        out.append(("tar 解压", cval or "."))
    return out


def find_write_violations(command, cwd, conda_env, config):
    """启发式检测 command 中落在允许区域之外的写/修改操作。返回违规描述列表，空=放行。"""
    c = config
    roots = (c["CODE_ROOT"], c["DATA_ROOT"]) + WRITE_EXEMPT_ROOTS
    cwd_n = norm_path(cwd or c["CODE_ROOT"], c["CODE_ROOT"], c)
    viol, seen = [], set()

    def add(v):
        if v not in seen:
            seen.add(v)
            viol.append(v)

    def check_target(kind, token):
        token = (token or "").strip().strip("'\"")
        if not token or token.startswith(("&", "-")) or token.isdigit():
            return
        if ENV_ASSIGN_RE.match(token):
            return
        p = norm_path(token, cwd_n, c)
        if is_under(p, DEVICE_TARGETS) or is_under(p, roots):
            return
        add(f"{kind}: {token}（解析为 {p}）")

    def check_cmd_pos(name):
        """命令位 token（已去路径）检查：系统级命令、带子命令的 mkfs。"""
        if name in SYSTEM_COMMANDS or MKFS_RE.fullmatch(name):
            add(f"系统级命令 {name}（修改系统状态，与路径无关）")

    def check_pip(exe, fl):
        """命令位是 pip 且带 install：按安装目标是否越界判定。"""
        if "/" in exe:
            if not is_under(norm_path(exe, cwd_n, c), roots):
                add(f"pip install 使用越界环境 {exe}")
        elif not (conda_env or "user" in fl):
            add("pip install 未指定 conda_env（会写入系统 python 目录）")

    def piped_shells(toks):
        """|、|& 之后进入的命令位若是 shell 则记录；sudo 和包装命令透明穿透。"""
        out, piped, i = set(), False, 0
        while i < len(toks):
            tok = toks[i]
            i += 1
            if tok in OP_TOKENS:
                piped = tok in ("|", "|&")
                continue
            if piped:
                base = tok.rsplit("/", 1)[-1]
                if base in WRAPPERS or base in ("sudo", "doas"):
                    continue                    # 透明跳过，真正的命令在后
                if SHELL_RE.fullmatch(base):
                    out.add(base)
                piped = False
        return out

    tokens = split_tokens(command)
    for shell in sorted(piped_shells(tokens)):
        add(f"管道执行 shell（| {shell}），可能任意写盘")
    if PROC_SUBST_RE.search(command):
        add("进程替换执行脚本（bash <(...) 等），可能任意写盘")

    write_targets, cd_targets = [], []
    write_ops = 0
    for m in REDIRECT_RE.finditer(command):
        tok = m.group(3).strip().strip("'\"")
        if not tok or tok.startswith(("&", "-")) or tok.isdigit() or ENV_ASSIGN_RE.match(tok):
            continue
        if is_under(norm_path(tok, cwd_n, c), DEVICE_TARGETS):
            continue                    # >/dev/null 之类
        write_ops += 1
        write_targets.append(("重定向写入", tok))

    def handle_simple(cmd, a, fl):
        nonlocal write_ops
        if cmd == "install" and any(f == "d" or (f.isalpha() and "d" in f) for f in fl):
            write_ops += len(a)                 # install -d 的位置参数全是新建目录
            write_targets.extend(("install -d 写入", x) for x in a)
        elif cmd in WRITE_ALL_ARGS:
            write_ops += len(a)
            write_targets.extend(("写入", x) for x in a)
        elif cmd in WRITE_SKIP_FIRST:
            write_ops += max(0, len(a) - 1)
            write_targets.extend(("写入", x) for x in a[1:])
        elif cmd in WRITE_LAST_ARG:
            if len(a) >= 2:
                write_ops += 1
                write_targets.append(("写入", a[-1]))
        elif cmd == "tee":
            write_ops += len(a)
            write_targets.extend(("tee 写入", x) for x in a)
        elif cmd == "sed" and any(f == "i" or f.startswith("i") for f in fl):
            write_ops += max(0, len(a) - 1)
            write_targets.extend(("sed -i 写入", x) for x in a[1:])
        elif cmd == "dd":
            for x in a:
                if x.startswith("of="):
                    write_ops += 1
                    write_targets.append(("dd 写入", x[3:]))
        elif cmd == "zip":
            if a:
                write_ops += 1
                write_targets.append(("zip 写入", a[0]))
        elif cmd == "unzip":
            write_ops += 1
            write_targets.extend(("解压", x) for x in a)       # -d 值已消费进 a；无 -d 则写 cwd
        elif cmd == "curl":
            write_ops += 1
            write_targets.extend(("curl 写入", x) for x in a)  # -o 值；否则写 cwd
        elif cmd == "wget":
            write_ops += 1
            write_targets.extend(("wget 写入", x) for x in a)  # -O 值；否则写 cwd
        elif cmd == "mktemp":
            write_ops += 1
            write_targets.extend(("mktemp 目录", x) for x in a)
        elif cmd in GZIP_CMDS:
            stdout = any(f in ("c", "stdout", "to-stdout") or (f.isalpha() and "c" in f) for f in fl)
            if not stdout:                      # -c/--stdout 只写标准输出
                write_ops += len(a)
                write_targets.extend(("压缩写入", x) for x in a)
        elif cmd == "find" and fl & FIND_WRITE_FLAGS:
            write_ops += len(a)                 # -delete/-exec 等可写任意路径
            write_targets.extend(("find 写入", x) for x in a)
        elif cmd == "git":
            if a and a[0] == "clean":
                write_ops += 1                  # 由 cwd/cd 越界规则判定
            elif "clone" in a:
                write_ops += 1
                idx = a.index("clone")
                if len(a) >= idx + 3:
                    write_targets.append(("git clone 目录", a[idx + 2]))
        elif cmd == "cd" and a:
            cd_targets.append(a[-1])

    cur, cur_raw, args, flags, expect, timeout_used = None, None, [], set(), None, False

    def end_cmd():
        nonlocal cur, cur_raw, args, flags, expect
        if cur is not None and cur not in WRAPPERS:
            handle_simple(cur, args, flags)
            if "install" in args:
                if PIP_EXE_RE.fullmatch(cur_raw or ""):
                    check_pip(cur_raw, flags)
                elif re.fullmatch(r"python[\d.]*", cur):
                    exe = next((x for x in args if PIP_EXE_RE.fullmatch(x)), None)
                    if exe:
                        check_pip(exe, flags)
        cur, cur_raw, args, flags, expect = None, None, [], set(), None

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if tok in OP_TOKENS:
            end_cmd()
            continue
        if tok in SKIP_TOKENS:
            continue
        if cur == "tar":
            sub = [tok]
            while i < len(tokens) and tokens[i] not in OP_TOKENS:
                sub.append(tokens[i])
                i += 1
            wt = tar_write_targets(sub)
            write_targets.extend(wt)
            write_ops += bool(wt)
            cur, cur_raw = None, None
            continue
        if expect:
            if cur == "git" and expect == "-C":
                cd_targets.append(tok)
            elif cur != "nice":
                args.append(tok)
            expect = None
            continue
        if tok.startswith("-") and tok != "-":
            flags.add(tok.lstrip("-"))
            if cur in CONSUMES and tok in CONSUMES[cur]:
                expect = tok
            continue
        if ENV_ASSIGN_RE.match(tok) and (cur is None or cur == "env"):
            continue
        if cur is None:
            base = tok.rsplit("/", 1)[-1]
            check_cmd_pos(base)
            cur, cur_raw = base, tok
            continue
        if cur == "timeout" and not timeout_used:
            timeout_used = True            # timeout 的第一个位置参数是时长
            continue
        if cur in WRAPPERS:
            base = tok.rsplit("/", 1)[-1]
            check_cmd_pos(base)            # 透明包装，真正的命令在后
            cur, cur_raw = base, tok
            continue
        args.append(tok)
    end_cmd()

    for kind, tok in write_targets:
        check_target(kind, tok)
    if write_ops and not is_under(cwd_n, roots):
        add(f"cwd 越界: {cwd_n}（写操作将落在受保护区域外）")
    if write_ops and cd_targets:
        bad = [t for t in cd_targets if not is_under(norm_path(t, cwd_n, c), roots)]
        if bad:
            add("cd 到越界目录后执行写操作: " + ", ".join(bad))
    return viol


def confirm_text(viol):
    shown = "；".join(viol[:5])
    more = f" 等 {len(viol)} 处" if len(viol) > 5 else ""
    return f"越界写需用户同意：{shown}{more}\n同意后同参重试并加 confirmed=true。"
